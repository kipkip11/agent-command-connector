from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.models import EngineStatus


def _make_test_app(tmp_path: Path):
    project_dir = tmp_path / "demo_repo"
    project_dir.mkdir()
    (project_dir / ".git").mkdir()

    cfg = GatewayConfig(
        api_token="secret-token-123",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path / "hermes",
        antigravity_home=tmp_path / "antigravity",
        dsh_home=tmp_path / "dsh",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)

    async def fake_status_agy():
        return EngineStatus(id="antigravity", name="Antigravity", subtitle="ACP", available=True, protocol="acp")

    async def fake_status_hermes():
        return EngineStatus(id="hermes", name="Hermes", subtitle="REST", available=True, protocol="hermes-runs")

    async def fake_status_harness():
        return EngineStatus(id="harness", name="Harness", subtitle="ACP", available=True, protocol="acp")

    rt.antigravity.get_status = fake_status_agy
    rt.hermes.get_status = fake_status_hermes
    rt.harness.get_status = fake_status_harness
    return create_app(rt), project_dir


def test_auth_and_endpoints(tmp_path: Path):
    app, project_dir = _make_test_app(tmp_path)
    client = TestClient(app)

    # /health is open
    assert client.get("/health").status_code == 200

    # /v1/* requires Bearer token
    assert client.get("/v1/engines").status_code == 401
    assert client.get("/v1/engines", headers={"Authorization": "Bearer wrong"}).status_code == 401

    headers = {"Authorization": "Bearer secret-token-123"}
    res = client.get("/v1/engines", headers=headers)
    assert res.status_code == 200
    assert len(res.json()["engines"]) == 4

    ws_res = client.get("/v1/workspaces", headers=headers)
    assert ws_res.status_code == 200
    paths = [w["path"] for w in ws_res.json()["workspaces"]]
    assert str(project_dir.resolve()) in paths

    # Path traversal outside allowed workspace roots must be rejected
    bad = client.post(
        "/v1/sessions",
        headers=headers,
        json={"engine": "antigravity", "cwd": "/etc"},
    )
    assert bad.status_code == 403

    # Git status endpoint works inside allowed roots and blocks outside
    git_ok = client.get("/v1/workspaces/git", headers=headers, params={"cwd": str(project_dir)})
    assert git_ok.status_code == 200
    assert git_ok.json()["is_git"] is True
    assert client.get("/v1/workspaces/git", headers=headers, params={"cwd": "/etc"}).status_code == 403


def test_websocket_auth_and_replay(tmp_path: Path):
    app, _ = _make_test_app(tmp_path)
    rt: GatewayRuntime = app.state.runtime
    client = TestClient(app)

    import asyncio
    asyncio.run(rt.bus.publish("ws_sess", "antigravity", "message.delta", {"delta": "Hi from Mac"}))

    with client.websocket_connect("/ws/sessions/ws_sess?token=secret-token-123&after_seq=0") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "message.delta"
        assert msg["data"]["delta"] == "Hi from Mac"
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong"


def test_send_prompt_fallbacks_cleanly_for_legacy_outside_cwd(tmp_path: Path):
    app, project_dir = _make_test_app(tmp_path)
    rt: GatewayRuntime = app.state.runtime
    seen_cwds: list[str | None] = []

    async def fake_start_prompt(session_id: str, prompt: str, **kwargs):
        seen_cwds.append(kwargs.get("cwd"))
        return {"run_id": "run_ok", "session_id": session_id}

    rt.antigravity.start_prompt = fake_start_prompt
    client = TestClient(app)
    res = client.post(
        "/v1/sessions/antigravity/legacy-1/prompt",
        headers={"Authorization": "Bearer secret-token-123"},
        params={"cwd": "/tmp/nonexistent-old-dir"},
        json={"prompt": "Xin chao"},
    )
    assert res.status_code == 200
    assert res.json()["run_id"] == "run_ok"
    assert seen_cwds == [str(tmp_path.resolve())]


def test_upload_attachment_and_prompt_injection(tmp_path: Path):
    app, project_dir = _make_test_app(tmp_path)
    rt: GatewayRuntime = app.state.runtime
    seen_prompts: list[str] = []

    async def fake_start_prompt(session_id: str, prompt: str, **kwargs):
        seen_prompts.append(prompt)
        return {"run_id": "run_att", "session_id": session_id}

    rt.antigravity.start_prompt = fake_start_prompt
    client = TestClient(app)
    hdr = {"Authorization": "Bearer secret-token-123"}

    assert client.post(
        "/v1/sessions/antigravity/s-att/attachments",
        files={"file": ("note.txt", b"hello", "text/plain")},
    ).status_code == 401

    up = client.post(
        "/v1/sessions/antigravity/s-att/attachments",
        headers=hdr,
        params={"cwd": str(project_dir)},
        files={"file": ("screen shot.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
    )
    assert up.status_code == 200
    att = up.json()["attachment"]
    assert att["is_image"] is True
    assert Path(att["path"]).is_file()

    pr = client.post(
        "/v1/sessions/antigravity/s-att/prompt",
        headers=hdr,
        params={"cwd": str(project_dir)},
        json={"prompt": "Kiem tra anh nay", "attachments": [att]},
    )
    assert pr.status_code == 200
    assert att["path"] in seen_prompts[0]
    assert "Kiem tra anh nay" in seen_prompts[0]


def test_sync_all_three_engines_and_history(tmp_path: Path):
    import json
    import sqlite3

    app, project_dir = _make_test_app(tmp_path)
    cfg: GatewayConfig = app.state.runtime.config

    # 1. Seed Antigravity IDE conversation_summaries.db + transcript.jsonl
    cfg.antigravity_home.mkdir(parents=True)
    agy_db = sqlite3.connect(str(cfg.antigravity_home / "conversation_summaries.db"))
    agy_db.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT DEFAULT '',
            preview TEXT DEFAULT '',
            last_modified_time TEXT DEFAULT '',
            workspace_uris TEXT DEFAULT '',
            status TEXT DEFAULT '',
            killed INTEGER DEFAULT 0
        )
        """
    )
    agy_db.execute(
        "CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id, chunk_index, user_body, agent_body)"
    )
    agy_db.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, 0)",
        (
            "agy-conv-1",
            "Build Hub UI",
            "Build Hub UI",
            "2026-12-17 14:00:00+00:00",
            json.dumps([project_dir.as_uri()]),
            "CASCADE_RUN_STATUS_IDLE",
        ),
    )
    agy_db.commit()
    agy_db.close()

    t_dir = cfg.antigravity_home / "brain" / "agy-conv-1" / ".system_generated" / "logs"
    t_dir.mkdir(parents=True)
    (t_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nFix UI\n</USER_REQUEST>"})
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "Done fixing UI", "thinking": "Checked layout"})
        + "\n",
        encoding="utf-8",
    )

    # 2. Seed Hermes state.db across default + custom profile 'dev'
    dev_dir = cfg.hermes_home / "profiles" / "dev"
    dev_dir.mkdir(parents=True)
    hdb = sqlite3.connect(str(dev_dir / "state.db"))
    hdb.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, title TEXT, display_name TEXT, cwd TEXT, git_repo_root TEXT,
            model TEXT, message_count INTEGER DEFAULT 0, started_at REAL, last_activity_at REAL,
            last_activity_description TEXT, hidden INTEGER DEFAULT 0, archived INTEGER DEFAULT 0
        )
        """
    )
    hdb.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,
            reasoning TEXT, reasoning_content TEXT, tool_name TEXT, active INTEGER DEFAULT 1
        )
        """
    )
    hdb.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
        ("hermes-dev-1", "Refactor gateway", None, str(project_dir), str(project_dir), "deepseek-chat", 2, 1797500000.0, 1797500100.0, "Completed"),
    )
    hdb.execute(
        "INSERT INTO messages (session_id, role, content, reasoning, tool_name, active) VALUES (?, 'user', 'Check repo', NULL, NULL, 1)",
        ("hermes-dev-1",),
    )
    hdb.execute(
        "INSERT INTO messages (session_id, role, content, reasoning, tool_name, active) VALUES (?, 'assistant', 'Repo is healthy', 'Checked tests', NULL, 1)",
        ("hermes-dev-1",),
    )
    hdb.commit()
    hdb.close()

    # 3. Seed Harness session_projcache
    proj_dir = cfg.dsh_home / "storages" / "session_projcache" / "sessions"
    proj_dir.mkdir(parents=True)
    (proj_dir / "session-dsh-1.json").write_text(
        json.dumps(
            {
                "version": 7,
                "record": {
                    "identity": {"cwd": str(project_dir), "createdAt": 1797500200000},
                    "rows": {
                        "title": {"val": "Audit API Security"},
                        "sessionListMetadata": {"val": {"lastPromptAt": 1797500300000}},
                        "turnOutline": {"val": {"turns": [{"prompt": "Audit", "response": "All clear"}]}},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(app)
    hdr = {"Authorization": "Bearer secret-token-123"}

    sync_res = client.post("/v1/sync", headers=hdr)
    assert sync_res.status_code == 200
    body = sync_res.json()
    assert body["counts"] == {"hq": 0, "antigravity": 1, "hermes": 1, "harness": 1}

    by_id = {s["session_id"]: s for s in body["sessions"]}
    assert by_id["agy-conv-1"]["cwd"] == str(project_dir.resolve())
    assert by_id["hermes-dev-1"]["profile"] == "dev"
    assert by_id["hermes-dev-1"]["cwd"] == str(project_dir.resolve())
    assert by_id["dsh-1"]["title"] == "Audit API Security"

    # Verify history endpoint serves turns for all 3 engines
    agy_hist = client.get("/v1/sessions/antigravity/agy-conv-1/messages", headers=hdr).json()["history"]
    assert [m["content"] for m in agy_hist] == ["Fix UI", "Done fixing UI"]

    hermes_hist = client.get("/v1/sessions/hermes/hermes-dev-1/messages", headers=hdr, params={"profile": "dev"}).json()["history"]
    assert [m["content"] for m in hermes_hist] == ["Check repo", "Repo is healthy"]

    dsh_hist = client.get("/v1/sessions/harness/dsh-1/messages", headers=hdr).json()["history"]
    assert [m["content"] for m in dsh_hist] == ["Audit", "All clear"]


def test_env_with_utf8_bom_parses_gateway_token_and_machine_id(tmp_path: Path, monkeypatch):
    from agent_gateway.config import ensure_gateway_token, ensure_relay_machine_id

    monkeypatch.delenv("GATEWAY_API_TOKEN", raising=False)
    monkeypatch.delenv("RELAY_MACHINE_ID", raising=False)

    state_dir = tmp_path / "win_state"
    state_dir.mkdir(parents=True)
    env_file = state_dir / "gateway.env"
    # Simulate PowerShell 5.1 Set-Content -Encoding UTF8 writing UTF-8 BOM before line 1
    env_file.write_bytes(
        b"\xef\xbb\xbfGATEWAY_API_TOKEN=hub-shared-token-xyz\r\n"
        b"RELAY_HUB_TOKEN=hub-shared-token-xyz\r\n"
        b"RELAY_HUB_URL=https://agent.hoangquoc.click\r\n"
    )

    assert ensure_gateway_token(state_dir) == "hub-shared-token-xyz"
    mid = ensure_relay_machine_id(state_dir)
    assert mid
    # Must NOT append a duplicate random GATEWAY_API_TOKEN
    content = env_file.read_text(encoding="utf-8-sig")
    assert content.count("GATEWAY_API_TOKEN=") == 1


def test_acp_bridge_for_desktop_ide_session_and_hermes_profile_keys(tmp_path: Path):
    import json
    from agent_gateway.acp_client import AcpError

    app, project_dir = _make_test_app(tmp_path)
    rt: GatewayRuntime = app.state.runtime

    # 1. Antigravity IDE conversation whose resume/load fail with "belongs to another app"
    cfg = rt.config
    t_dir = cfg.antigravity_home / "brain" / "ide-only-uuid" / ".system_generated" / "logs"
    t_dir.mkdir(parents=True)
    (t_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nPrevious turn\n</USER_REQUEST>"})
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "Previous answer"})
        + "\n",
        encoding="utf-8",
    )

    seen_acp_prompts: list[tuple[str, str]] = []

    async def fake_ensure_started():
        return None

    async def fake_request(method: str, params=None, *, timeout: float = 60.0):
        params = params or {}
        if method in ("session/resume", "session/load"):
            raise AcpError("Session not found: belongs to another app")
        if method == "session/new":
            return {"sessionId": "acp-bridged-99"}
        if method == "session/prompt":
            sid = params["sessionId"]
            text = params["prompt"][0]["text"]
            seen_acp_prompts.append((sid, text))
            await rt.antigravity._on_notification(
                "session/update",
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": [{"type": "text", "text": "Bridged reply OK"}],
                    },
                },
            )
            return {"stopReason": "end_turn"}
        return {}

    rt.antigravity._client.ensure_started = fake_ensure_started
    rt.antigravity._client.request = fake_request

    # 2. Hermes profile custom API key resolution
    dev_dir = cfg.hermes_home / "profiles" / "dev"
    dev_dir.mkdir(parents=True, exist_ok=True)
    (dev_dir / ".env").write_text("API_SERVER_KEY=dev-secret-999\n", encoding="utf-8")
    assert rt.hermes._headers("dev")["Authorization"] == "Bearer dev-secret-999"

    with TestClient(app) as client:
        hdr = {"Authorization": "Bearer secret-token-123"}

        # Home dir git status check returns 200 non-git cleanly (no 403 error spam)
        home_git = client.get("/v1/workspaces/git", headers=hdr, params={"cwd": str(Path.home())})
        assert home_git.status_code == 200
        assert home_git.json()["is_git"] is False

        pr = client.post(
            "/v1/sessions/antigravity/ide-only-uuid/prompt",
            headers=hdr,
            params={"cwd": str(project_dir)},
            json={"prompt": "Continue work"},
        )
        assert pr.status_code == 200
        import time
        for _ in range(30):
            if seen_acp_prompts:
                break
            time.sleep(0.05)
        assert seen_acp_prompts
        assert seen_acp_prompts[0][0] == "acp-bridged-99"
        assert "Previous turn" in seen_acp_prompts[0][1]
        assert "Continue work" in seen_acp_prompts[0][1]

        msgs = client.get("/v1/sessions/antigravity/ide-only-uuid/messages", headers=hdr).json()
        assert any(
            ev["type"] == "message.delta" and ev["data"]["delta"] == "Bridged reply OK"
            for ev in msgs["events"]
        )


def test_bootstrap_quota_reconnect_and_hermes_circuit_breaker(tmp_path: Path):
    import json
    from agent_gateway.models import EngineQuotaSummary, QuotaBucket, QuotaGroup

    app, _ = _make_test_app(tmp_path)
    rt: GatewayRuntime = app.state.runtime
    hdr = {"Authorization": "Bearer secret-token-123"}

    # Seed Harness projcache tokenUsage so /v1/quota surfaces it
    dsh_dir = rt.config.dsh_home / "storages" / "session_projcache" / "sessions"
    dsh_dir.mkdir(parents=True, exist_ok=True)
    (dsh_dir / "session-dsh-tok.json").write_text(
        json.dumps(
            {
                "version": 1,
                "record": {
                    "identity": {"cwd": str(tmp_path), "createdAt": 1700000000000},
                    "rows": {
                        "tokenUsage": {
                            "val": {
                                "totals": {
                                    "uncachedInputTokens": 1200,
                                    "outputTokens": 340,
                                    "cacheReadTokens": 800,
                                    "cacheWriteTokens": 0,
                                }
                            }
                        },
                        "contextPressure": {"val": {"surfaceTokens": 2000}},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    async def fake_agy_quota(force: bool = False):
        return EngineQuotaSummary(
            engine="antigravity",
            available=True,
            account_email="user@example.com",
            account_tier="Google AI Pro",
            groups=[
                QuotaGroup(
                    name="Gemini Models",
                    buckets=[QuotaBucket(id="gemini-5h", name="Five Hour Limit", window="5h", remaining_fraction=0.75)],
                )
            ],
        )

    rt.antigravity.get_quota = fake_agy_quota
    client = TestClient(app)

    boot = client.get("/v1/bootstrap", headers=hdr)
    assert boot.status_code == 200
    bdata = boot.json()
    assert bdata["ok"] is True
    assert len(bdata["engines"]) == 4
    assert any(q["engine"] == "antigravity" and q["account_email"] == "user@example.com" for q in bdata["quotas"])

    qres = client.get("/v1/quota", headers=hdr, params={"session_id": "dsh-tok"})
    assert qres.status_code == 200
    dsh_q = next(q for q in qres.json()["quotas"] if q["engine"] == "harness")
    assert dsh_q["token_usage"]["session"]["input_tokens"] == 1200
    assert dsh_q["token_usage"]["session"]["surface_tokens"] == 2000

    reconn = client.post("/v1/engines/antigravity/reconnect", headers=hdr)
    assert reconn.status_code == 200
    assert reconn.json()["ok"] is True

    # include_history=false skips history list even when after_seq=0
    no_hist = client.get(
        "/v1/sessions/harness/dsh-tok/messages",
        headers=hdr,
        params={"after_seq": 0, "include_history": "false"},
    )
    assert no_hist.status_code == 200
    assert no_hist.json()["history"] == []


def test_offline_engines_still_expose_google_hermes_and_harness_models(tmp_path: Path):
    from agent_gateway.adapters.antigravity import AntigravityAdapter
    from agent_gateway.adapters.harness import HarnessAdapter
    from agent_gateway.adapters.hermes import HermesAdapter
    from agent_gateway.stream_bus import SessionStreamBus
    import asyncio

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text(
        """
model:
  default: gemini-2.5-pro
custom_providers:
  - base_url: http://localhost:1909/v1
    model: gemini-4-neon-high
    models:
      gemini-2.5-flash: {}
      agy::gemini-4-neon-high: {}
      deepseek::deepseek-v4.1-flash: {}
""",
        encoding="utf-8",
    )

    cfg = GatewayConfig(
        api_token="t",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:19998",
        hermes_home=hermes_home,
        antigravity_home=tmp_path / "agy",
        dsh_home=tmp_path / "dsh",
        agy_bin="",
        harness_cmd=[],
    )
    bus = SessionStreamBus()

    async def _run():
        agy = AntigravityAdapter(cfg, bus)
        hrm = HermesAdapter(cfg, bus)
        dsh = HarnessAdapter(cfg, bus)
        try:
            agy_s = await agy.get_status()
            hrm_s = await hrm.get_status()
            dsh_s = await dsh.get_status()
            return agy_s, hrm_s, dsh_s
        finally:
            await hrm.shutdown()

    agy_s, hrm_s, dsh_s = asyncio.run(_run())
    assert len(agy_s.models) >= 20
    assert any("Google" in (m.group or "") for m in agy_s.models)
    assert any(m.id == "gemini-2.5-flash" and "Google" in (m.group or "") for m in hrm_s.models)
    assert len(dsh_s.models) >= 5


def test_auto_approve_policy_and_idempotent_approval_endpoint(tmp_path: Path):
    import asyncio

    cfg = GatewayConfig(
        api_token="secret-auto",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        agy_bin="",
        harness_cmd=[],
    )
    assert cfg.approval_mode == "auto"
    assert cfg.should_auto_approve("pytest -q", "Run tests") is True
    assert cfg.should_auto_approve("rm -rf /", "Delete root") is True

    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    headers = {"Authorization": "Bearer secret-auto"}

    with TestClient(app) as client:
        # 1. Settings endpoint defaults to auto
        r_get = client.get("/v1/settings/approval", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["mode"] == "auto"
        assert r_get.json()["auto_approve"] is True

        # 2. Switch to auto_safe and verify destructive command guard
        r_put = client.put("/v1/settings/approval", headers=headers, json={"mode": "auto_safe"})
        assert r_put.status_code == 200
        assert r_put.json()["mode"] == "auto_safe"
        assert cfg.should_auto_approve("pytest -q", "Run tests") is True
        assert cfg.should_auto_approve("rm -rf /", "Wipe disk") is False

        # 3. Missing/already-resolved approval responds idempotently (200, never 404)
        r_stale = client.post(
            "/v1/approvals/stale-req-123/respond",
            headers=headers,
            json={"request_id": "stale-req-123", "choice": "once"},
        )
        assert r_stale.status_code == 200
        assert r_stale.json()["ok"] is True
        assert r_stale.json()["already_resolved"] is True

        # 4. ACP _on_permission_request auto-approves immediately without blocking
        async def _check_acp_auto():
            cfg.set_approval_mode("auto")
            outcome = await rt.antigravity._on_permission_request(
                {
                    "sessionId": "sess-auto-1",
                    "toolCall": {"title": "Run pytest", "rawInput": {"command": "pytest -q"}},
                    "options": [
                        {"optionId": "allow-once", "kind": "allow_once"},
                        {"optionId": "allow-always", "kind": "allow_always"},
                        {"optionId": "reject-once", "kind": "reject_once"},
                    ],
                }
            )
            pending = await rt.bus.list_approvals()
            return outcome, pending

        outcome, pending = asyncio.run(_check_acp_auto())
        assert outcome == {"outcome": {"outcome": "selected", "optionId": "allow-always"}}
        assert pending == []


def test_global_events_ws_and_compact_bootstrap(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="secret-ws",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    headers = {"Authorization": "Bearer secret-ws"}

    with TestClient(app) as client:
        r_boot = client.get("/v1/bootstrap", headers=headers)
        assert r_boot.status_code == 200
        assert r_boot.json()["approval_mode"] == "auto"

        with client.websocket_connect("/ws/events?token=secret-ws") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
            assert hello["approval_mode"] == "auto"
            rt.broadcast_global("sessions.updated", {"reason": "test"})
            ev = ws.receive_json()
            assert ev["type"] == "sessions.updated"
            assert ev["data"]["reason"] == "test"
            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"




