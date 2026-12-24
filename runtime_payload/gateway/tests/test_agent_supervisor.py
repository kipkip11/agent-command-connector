from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_gateway.agent_supervisor import HeadlessAgentSupervisor
from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig


class _FakeProc:
    def __init__(self, pid: int = 42424) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9


class _FakeAcpClient:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.is_running = False
        self._proc = _FakeProc(pid=51515)
        self._last_stderr = ["[acp] ready"]
        self.start_calls = 0
        self.close_calls = 0
        self._fail_times = fail_times

    async def ensure_started(self) -> None:
        self.start_calls += 1
        if self.start_calls <= self._fail_times:
            raise RuntimeError("transient boot failure")
        self.is_running = True

    async def close(self) -> None:
        self.close_calls += 1
        self.is_running = False

    def reconfigure(self, **kwargs: Any) -> None:
        pass


@pytest.mark.asyncio
async def test_supervisor_hermes_collision_guard_and_headless_auto_spawn(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="sup-secret",
        state_dir=tmp_path / "state",
        hermes_home=tmp_path / "hermes",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    try:
        hermes_up = True
        spawned: list[str] = []

        async def _probe() -> bool:
            return hermes_up

        async def _spawn(binary: str) -> _FakeProc:
            nonlocal hermes_up
            spawned.append(binary)
            hermes_up = True
            return _FakeProc(pid=77701)

        sup = HeadlessAgentSupervisor(
            rt,
            probe_hermes_fn=_probe,
            spawn_hermes_fn=_spawn,
            enable_background_loop=False,
        )
        sup._hermes_bin = "/usr/local/bin/hermes"

        # Case 1: External Hermes already online -> MUST NOT spawn duplicate!
        await sup.reconcile_once()
        assert spawned == []
        st1 = await sup.get_engine_status("hermes")
        assert st1["running"] is True
        assert st1["mode"] == "external_running"

        # Case 2: External Hermes offline -> supervisor spawns hidden process and marks managed_headless
        hermes_up = False
        await sup.reconcile_once()
        assert spawned == ["/usr/local/bin/hermes"]
        st2 = await sup.get_engine_status("hermes")
        assert st2["running"] is True
        assert st2["mode"] == "managed_headless"
        assert st2["pid"] == 77701

        # Case 3: Manual stop terminates managed process & respects manually_stopped during reconcile
        hermes_up = False
        st3 = await sup.stop_engine("hermes")
        assert st3["running"] is False
        await sup.reconcile_once()
        assert len(spawned) == 1  # Not restarted because user manually stopped it
        await sup.shutdown()
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_supervisor_acp_engines_headless_and_crash_loop_guard(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="sup-acp-secret",
        state_dir=tmp_path / "state",
        hermes_home=tmp_path / "hermes",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="/usr/local/bin/agy",
        harness_cmd=["/usr/local/bin/dsh", "--profile", "acp"],
    )
    rt = GatewayRuntime(cfg)
    try:
        fake_agy = _FakeAcpClient()
        fake_dsh = _FakeAcpClient(fail_times=10)
        rt.antigravity._client = fake_agy  # type: ignore[assignment]
        rt.harness._client = fake_dsh  # type: ignore[assignment]

        async def _probe_false() -> bool:
            return False

        sup = HeadlessAgentSupervisor(
            rt,
            probe_hermes_fn=_probe_false,
            enable_background_loop=False,
        )
        sup._hermes_bin = ""

        await sup.reconcile_once()
        assert fake_agy.is_running is True
        st_agy = await sup.get_engine_status("antigravity")
        assert st_agy["mode"] == "managed_headless"
        assert st_agy["pid"] == 51515

        # Crash-loop guard: after MAX_RESTARTS_PER_WINDOW auto-attempts, further auto starts pause
        for _ in range(HeadlessAgentSupervisor.MAX_RESTARTS_PER_WINDOW + 2):
            await sup.start_engine("harness", manual=False)
        assert fake_dsh.start_calls == HeadlessAgentSupervisor.MAX_RESTARTS_PER_WINDOW
        st_dsh = await sup.get_engine_status("harness")
        assert "crash-loop" in st_dsh["last_error"]
        await sup.shutdown()
    finally:
        await rt.shutdown()


def test_supervisor_http_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENT_SUPERVISOR_DISABLED", "1")
    cfg = GatewayConfig(
        api_token="sup-http-secret",
        state_dir=tmp_path / "state",
        hermes_home=tmp_path / "hermes",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "gateway.log").write_text("line1\nline2\n", encoding="utf-8")

    app = create_app(rt)
    headers = {"Authorization": "Bearer sup-http-secret"}
    with TestClient(app) as client:
        r = client.get("/v1/supervisor/status", headers=headers)
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert len(data["engines"]) == 4
        assert {e["id"] for e in data["engines"]} == {"antigravity", "hermes", "harness", "hq"}

        r_cfg = client.put(
            "/v1/supervisor/config",
            headers=headers,
            json={"auto_start": {"hermes": False}, "overrides": {"hermes_bin": ""}},
        )
        assert r_cfg.status_code == 200
        assert r_cfg.json()["auto_start"]["hermes"] is False

        r_log = client.get("/v1/supervisor/logs?source=gateway&tail=20", headers=headers)
        assert r_log.status_code == 200
        assert "line2" in r_log.json()["lines"]


@pytest.mark.asyncio
async def test_supervisor_hermes_uses_headless_acp_when_api_server_disabled(tmp_path: Path):
    from agent_gateway.config import _find_hermes_acp_cmd_and_env

    # Fake Hermes embedded runtime layout (simulates Windows broken uv trampoline / junction bypass)
    h_home = tmp_path / "hermes"
    agent_dir = h_home / "hermes-agent"
    (agent_dir / "acp_adapter").mkdir(parents=True)
    site_pkgs = agent_dir / "venv" / ("Lib" if __import__("sys").platform == "win32" else "lib/python3.11") / "site-packages"
    site_pkgs.mkdir(parents=True)
    py_dir = agent_dir / ".hermes-runtime" / "python" / "cpython-3.11.16-test"
    py_bin = py_dir / ("python.exe" if __import__("sys").platform == "win32" else "bin/python3")
    py_bin.parent.mkdir(parents=True)
    py_bin.write_text("", encoding="utf-8")

    cmd, env = _find_hermes_acp_cmd_and_env(hermes_home=h_home)
    assert cmd == [str(py_bin), "-m", "acp_adapter.entry"]
    assert "--accept-hooks" not in cmd
    assert env["HERMES_HOME"] == str(h_home)
    assert str(agent_dir) in env["PYTHONPATH"]

    cfg = GatewayConfig(
        api_token="sup-hermes-acp",
        state_dir=tmp_path / "state",
        hermes_home=h_home,
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
        hermes_acp_cmd=cmd,
        hermes_acp_env=env,
    )
    rt = GatewayRuntime(cfg)
    try:
        fake_hermes_acp = _FakeAcpClient()
        assert rt.hermes._acp_fallback is not None
        rt.hermes._acp_fallback._client = fake_hermes_acp  # type: ignore[assignment]

        async def _probe_false() -> bool:
            return False

        sup = HeadlessAgentSupervisor(
            rt,
            probe_hermes_fn=_probe_false,
            enable_background_loop=False,
        )
        sup._hermes_bin = "/fake/hermes"

        await sup.reconcile_once()
        assert fake_hermes_acp.is_running is True
        st = await sup.get_engine_status("hermes")
        assert st["running"] is True
        assert st["mode"] == "managed_headless"
        assert st["pid"] == 51515

        st_stop = await sup.stop_engine("hermes")
        assert st_stop["running"] is False
        assert fake_hermes_acp.close_calls == 1
        await sup.shutdown()
    finally:
        await rt.shutdown()
