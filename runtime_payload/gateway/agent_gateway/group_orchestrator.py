from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from contextlib import suppress
from typing import Any, Awaitable, Callable

logger = logging.getLogger("agent_gateway.group")

_MENTION_RE = re.compile(r"@([A-Za-z0-9_.\-]+)")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _slug_name(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (raw or "").lower()).strip("-")


def parse_group_mentions(
    text: str,
    members: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], str]:
    """Parses @all or @machine mentions from a Group message.

    Returns (routing_kind, matched_members, cleaned_prompt) where routing_kind is one of:
      - 'broadcast' (@all / @moinguoi / @tatca)
      - 'mentions'  (specific @machine_id or @name matched)
      - 'default'   (no explicit mentions -> follow room dispatch_mode)
    """
    tokens = _MENTION_RE.findall(text or "")
    if not tokens:
        return "default", [], (text or "").strip()

    lower_tokens = [t.lower() for t in tokens]
    if any(t in ("all", "tatca", "moinguoi", "everyone") for t in lower_tokens):
        cleaned = _MENTION_RE.sub("", text).strip()
        return "broadcast", list(members), cleaned or text.strip()

    matched: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for tok in lower_tokens:
        tok_slug = _slug_name(tok)
        for m in members:
            mid = str(m.get("machine_id") or "")
            if not mid or mid in seen_ids:
                continue
            name_slug = _slug_name(str(m.get("name") or ""))
            host_slug = _slug_name(str(m.get("hostname") or ""))
            if tok == mid.lower() or tok_slug in (mid.lower(), name_slug, host_slug) or (
                len(tok_slug) >= 3 and (tok_slug in name_slug or tok_slug in mid.lower())
            ):
                seen_ids.add(mid)
                matched.append(m)

    if matched:
        cleaned = _MENTION_RE.sub("", text).strip()
        return "mentions", matched, cleaned or text.strip()
    return "default", [], (text or "").strip()


def extract_lead_plan(raw_reply: str, eligible_ids: set[str]) -> tuple[str, list[dict[str, Any]]] | None:
    """Extracts structured JSON DAG task plan emitted by the Lead machine, if present.

    Supports both simple `{machine_id, task}` and DAG `{id, machine_id, task, depends_on, verify_criteria}`.
    """
    if not raw_reply:
        return None
    candidates: list[str] = []
    m_fence = _JSON_FENCE_RE.search(raw_reply)
    if m_fence:
        candidates.append(m_fence.group(1))
    first_brace = raw_reply.find("{")
    last_brace = raw_reply.rfind("}")
    if first_brace >= 0 and last_brace > first_brace:
        candidates.append(raw_reply[first_brace : last_brace + 1])

    for blob in candidates:
        try:
            obj = json.loads(blob)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        raw_assignments = obj.get("assignments")
        if not isinstance(raw_assignments, list):
            continue
        valid: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        for idx, item in enumerate(raw_assignments):
            if not isinstance(item, dict):
                continue
            mid = str(item.get("machine_id") or "").strip()
            task = str(item.get("task") or "").strip()
            if not (mid and task and mid in eligible_ids):
                continue
            raw_tid = str(item.get("id") or f"t{idx + 1}").strip() or f"t{idx + 1}"
            while raw_tid in used_ids:
                raw_tid = f"{raw_tid}_{idx + 1}"
            used_ids.add(raw_tid)
            raw_deps = item.get("depends_on")
            deps: list[str] = []
            if isinstance(raw_deps, list):
                deps = [str(d).strip() for d in raw_deps if str(d).strip()]
            elif isinstance(raw_deps, str) and raw_deps.strip():
                deps = [raw_deps.strip()]
            verify = str(item.get("verify_criteria") or "").strip()
            valid.append(
                {
                    "id": raw_tid,
                    "machine_id": mid,
                    "task": task,
                    "depends_on": deps,
                    "verify_criteria": verify,
                }
            )
        if valid:
            # Filter depends_on to valid IDs and strip self-dependencies
            valid_id_set = {item["id"] for item in valid}
            for item in valid:
                item["depends_on"] = [
                    d for d in item["depends_on"] if d in valid_id_set and d != item["id"]
                ]
            summary = str(obj.get("plan_summary") or "").strip()
            return summary, valid
    return None


def compute_dag_waves(assignments: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Partitions DAG task assignments into topological execution waves.

    Wave 1 contains tasks with no unsatisfied dependencies; subsequent waves run
    once their upstream `depends_on` tasks complete. Any cyclic leftovers are placed
    into a final wave so orchestration never deadlocks.
    """
    remaining = list(assignments)
    completed_ids: set[str] = set()
    waves: list[list[dict[str, Any]]] = []

    while remaining:
        ready = [
            item
            for item in remaining
            if all(dep in completed_ids for dep in (item.get("depends_on") or []))
        ]
        if not ready:
            # Break cycle gracefully by releasing remaining items together
            waves.append(remaining)
            break
        waves.append(ready)
        for item in ready:
            completed_ids.add(str(item.get("id") or ""))
        ready_ids = {str(item.get("id") or "") for item in ready}
        remaining = [item for item in remaining if str(item.get("id") or "") not in ready_ids]

    return waves


def format_agent_card_line(machine: dict[str, Any], card: dict[str, Any] | None = None) -> str:
    """Formats a compact A2A-style Agent Card line for the Lead Planner prompt."""
    mid = str(machine.get("machine_id") or "")
    name = str(machine.get("name") or mid)
    os_name = str(machine.get("os") or "Unknown")
    parts = [f'machine_id="{mid}"', f'name="{name}"', f'os="{os_name}"']
    if isinstance(card, dict):
        arch = str(card.get("arch") or "").strip()
        if arch:
            parts.append(f'arch="{arch}"')
        engines = card.get("engines") or []
        if engines:
            parts.append(f"engines=[{', '.join(str(e) for e in engines)}]")
        tools = card.get("tools") or []
        if tools:
            parts.append(f"tools=[{', '.join(str(t) for t in tools[:12])}]")
    return "- " + " | ".join(parts)


MachineExecutor = Callable[[dict[str, Any], str, str, str], Awaitable[str]]
ProgressCallback = Callable[[str], None]


class GroupOrchestrator:
    """Coordinates Multi-Machine Group War Rooms (A2A Agent Cards, Shared Blackboard, DAG Waves, Retry & Synthesis)."""

    _AGENT_CARD_TTL_S = 60.0
    _LIVE_PREVIEW_INTERVAL_S = 2.5

    def __init__(
        self,
        runtime: Any,
        *,
        custom_executor: MachineExecutor | None = None,
    ) -> None:
        self._rt = runtime
        self._custom_executor = custom_executor
        self._active_runs: dict[str, asyncio.Task[None]] = {}
        self._room_machine_sessions: dict[tuple[str, str], str] = {}
        self._agent_card_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def is_room_running(self, room_id: str) -> bool:
        task = self._active_runs.get(room_id)
        return task is not None and not task.done()

    def _emit_room_update(self, room_id: str, reason: str) -> None:
        self._rt.broadcast_global("group.updated", {"room_id": room_id, "reason": reason})

    async def start_message(
        self,
        room_id: str,
        *,
        text: str,
        sender_name: str,
        all_machines: list[dict[str, Any]],
        is_admin: bool,
        caller_owner_id: str,
    ) -> dict[str, Any]:
        room = self._rt.fleet_store.get_group_room(room_id)
        if room is None:
            raise KeyError("Không tìm thấy phòng nhóm.")
        if self.is_room_running(room_id):
            raise RuntimeError("Phòng nhóm đang có tác vụ chạy. Hãy chờ hoàn tất hoặc bấm Dừng toàn Group.")

        cleaned_text = (text or "").strip()
        if not cleaned_text:
            raise ValueError("Nội dung yêu cầu không được để trống.")

        user_msg = self._rt.fleet_store.append_group_message(
            room_id,
            sender_role="user",
            sender_name=sender_name or "Bạn",
            content=cleaned_text,
        )
        self._rt.fleet_store.set_group_room_status(room_id, "running")
        self._emit_room_update(room_id, "user_message")

        machine_map = {str(m["machine_id"]): m for m in all_machines}
        members = [
            machine_map[mid]
            for mid in room["member_machine_ids"]
            if mid in machine_map
        ]

        task = asyncio.create_task(
            self._run_turn(
                room=room,
                user_text=cleaned_text,
                user_msg_id=int(user_msg.get("id") or 0),
                members=members,
                is_admin=is_admin,
                caller_owner_id=caller_owner_id,
            )
        )
        self._active_runs[room_id] = task
        return user_msg

    async def stop_room(self, room_id: str) -> bool:
        task = self._active_runs.pop(room_id, None)
        was_running = task is not None and not task.done()
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=3.0)
        self._rt.fleet_store.set_group_room_status(room_id, "idle")
        if was_running:
            self._rt.fleet_store.append_group_message(
                room_id,
                sender_role="system",
                sender_name="Hệ thống",
                content="⏹ Đã dừng toàn bộ tác vụ trong Group theo yêu cầu.",
            )
        self._emit_room_update(room_id, "stopped")
        return was_running

    async def shutdown(self) -> None:
        for rid, task in list(self._active_runs.items()):
            if not task.done():
                task.cancel()
            self._active_runs.pop(rid, None)

    def _eligible_members(
        self,
        *,
        lead_id: str,
        members: list[dict[str, Any]],
        is_admin: bool,
        caller_owner_id: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        eligible: list[dict[str, Any]] = []
        skipped: list[str] = []
        for m in members:
            mid = str(m.get("machine_id") or "")
            mname = str(m.get("name") or mid)
            if not m.get("connected", False):
                skipped.append(f"{mname} (đang offline)")
                continue
            if mid != lead_id:
                allowed, reason = self._rt.fleet_store.can_collaborate(
                    lead_id,
                    mid,
                    source_owner=caller_owner_id,
                    target_owner=str(m.get("owner_user_id") or "__master__"),
                    is_admin=is_admin,
                )
                if not allowed:
                    skipped.append(f"{mname} ({reason})")
                    continue
            eligible.append(m)
        return eligible, skipped

    def _build_group_memory_block(
        self,
        room_id: str,
        *,
        exclude_msg_id: int = 0,
        limit: int = 8,
    ) -> str:
        """Builds a compact Shared Blackboard memory snippet from recent Group messages."""
        try:
            msgs = self._rt.fleet_store.list_group_messages(room_id, limit=limit + 6)
        except Exception:
            return ""
        relevant: list[str] = []
        for m in msgs:
            if exclude_msg_id and int(m.get("id") or 0) == exclude_msg_id:
                continue
            role = str(m.get("sender_role") or "")
            if role == "system":
                continue
            name = str(m.get("sender_name") or role or "Agent")
            content = str(m.get("content") or "").strip()
            if not content:
                continue
            snippet = content if len(content) <= 420 else (content[:417].rstrip() + "...")
            relevant.append(f"[{role.upper()} · {name}]: {snippet}")
        if not relevant:
            return ""
        return "\n".join(relevant[-limit:])

    async def _fetch_single_agent_card(self, machine: dict[str, Any]) -> dict[str, Any]:
        """Discovers real OS, architecture, installed tools, and online engines (A2A Agent Card)."""
        mid = str(machine.get("machine_id") or "")
        now = time.monotonic()
        cached = self._agent_card_cache.get(mid)
        if cached and (now - cached[0]) < self._AGENT_CARD_TTL_S:
            return dict(cached[1])

        card: dict[str, Any] = {
            "machine_id": mid,
            "name": str(machine.get("name") or mid),
            "os": str(machine.get("os") or "Unknown"),
            "arch": "",
            "engines": [],
            "tools": [],
        }
        # Allow tests or pre-populated machine dicts to provide capabilities directly
        if isinstance(machine.get("capabilities"), dict):
            caps = machine["capabilities"]
            card["arch"] = str(caps.get("arch") or "")
            tools_map = caps.get("tools") or {}
            if isinstance(tools_map, dict):
                card["tools"] = sorted(k for k, v in tools_map.items() if v)
            elif isinstance(tools_map, list):
                card["tools"] = [str(t) for t in tools_map if t]
            if isinstance(caps.get("engines"), list):
                card["engines"] = [str(e) for e in caps["engines"] if e]
            self._agent_card_cache[mid] = (now, card)
            return dict(card)

        if self._custom_executor is not None:
            # Skip live network probes when running under unit test fake executor
            return card

        is_hub = mid == "hub" or bool(machine.get("is_hub"))
        if is_hub:
            with suppress(Exception):
                from . import remote_worker
                caps = await asyncio.to_thread(remote_worker.probe_capabilities)
                card["arch"] = str(caps.get("arch") or "")
                tools_map = caps.get("tools") or {}
                if isinstance(tools_map, dict):
                    card["tools"] = sorted(k for k, v in tools_map.items() if v)
            online_engs: list[str] = []
            for eng_id in ("antigravity", "hermes", "harness", "hq"):
                with suppress(Exception):
                    ad = self._rt.adapter_for(eng_id)
                    status_fn = getattr(ad, "status", None)
                    if callable(status_fn):
                        st = await status_fn()
                        if isinstance(st, dict) and st.get("available"):
                            online_engs.append(eng_id)
            card["engines"] = online_engs
        else:
            conn = self._rt.relay_hub.get(mid)
            if conn is not None:
                tok = conn.spoke_token or self._rt.config.api_token

                async def _probe(path: str) -> dict[str, Any] | None:
                    with suppress(Exception):
                        st, _, body = await self._rt.relay_hub.forward_http(
                            mid,
                            method="GET",
                            path=path,
                            query="",
                            headers={},
                            body=b"",
                            timeout=8.0,
                            override_bearer_token=tok,
                        )
                        if st == 200 and body:
                            data = json.loads(body.decode("utf-8"))
                            if isinstance(data, dict):
                                return data
                    return None

                caps_data, eng_data = await asyncio.gather(
                    _probe("/v1/remote/capabilities"),
                    _probe("/v1/engines"),
                )
                if isinstance(caps_data, dict):
                    card["arch"] = str(caps_data.get("arch") or "")
                    tools_map = caps_data.get("tools") or {}
                    if isinstance(tools_map, dict):
                        card["tools"] = sorted(k for k, v in tools_map.items() if v)
                if isinstance(eng_data, dict):
                    eng_list = eng_data.get("engines") or []
                    card["engines"] = [
                        str(e.get("id"))
                        for e in eng_list
                        if isinstance(e, dict) and e.get("available") and e.get("id")
                    ]

        self._agent_card_cache[mid] = (now, card)
        return dict(card)

    async def _fetch_agent_cards(self, eligible: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        cards = await asyncio.gather(*[self._fetch_single_agent_card(m) for m in eligible])
        return {str(c["machine_id"]): c for c in cards}

    @staticmethod
    def _is_transient_or_empty_failure(reply: str) -> bool:
        cleaned = (reply or "").strip()
        if not cleaned:
            return True
        if cleaned.startswith("⚠️"):
            lower = cleaned.lower()
            transient_markers = ("timeout", "timed out", "502", "503", "504", "connection", "temporar", "quá hạn")
            if any(tok in lower for tok in transient_markers):
                return True
        return False

    async def _run_turn(
        self,
        *,
        room: dict[str, Any],
        user_text: str,
        user_msg_id: int = 0,
        members: list[dict[str, Any]],
        is_admin: bool,
        caller_owner_id: str,
    ) -> None:
        room_id = room["room_id"]
        engine = str(room.get("engine") or "antigravity")
        lead_id = str(room.get("lead_machine_id") or (members[0]["machine_id"] if members else "hub"))
        run_id = f"grun_{secrets.token_hex(5)}"

        try:
            eligible, skipped = self._eligible_members(
                lead_id=lead_id,
                members=members,
                is_admin=is_admin,
                caller_owner_id=caller_owner_id,
            )
            if skipped:
                self._rt.fleet_store.append_group_message(
                    room_id,
                    sender_role="system",
                    sender_name="Hệ thống",
                    content="ℹ️ Máy bỏ qua lượt này: " + "; ".join(skipped),
                )
                self._emit_room_update(room_id, "notice")

            if not eligible:
                self._rt.fleet_store.append_group_message(
                    room_id,
                    sender_role="system",
                    sender_name="Hệ thống",
                    content="⚠️ Không có máy nào đang online và hợp lệ trong Group để thực thi yêu cầu này.",
                )
                return

            memory_block = self._build_group_memory_block(room_id, exclude_msg_id=user_msg_id, limit=8)
            routing, mentioned, cleaned_prompt = parse_group_mentions(user_text, eligible)
            effective_mode = room.get("dispatch_mode") or "lead_auto"

            # Mode 1: Direct @mention(s)
            if routing == "mentions":
                await self._dispatch_parallel(
                    room_id=room_id,
                    run_id=run_id,
                    engine=engine,
                    lead_id=lead_id,
                    assignments=[(m, cleaned_prompt) for m in mentioned],
                    eligible_pool=eligible,
                    memory_block=memory_block,
                )
                return

            # Mode 2: @all broadcast or room default = broadcast
            if routing == "broadcast" or effective_mode == "broadcast":
                await self._dispatch_parallel(
                    room_id=room_id,
                    run_id=run_id,
                    engine=engine,
                    lead_id=lead_id,
                    assignments=[(m, cleaned_prompt) for m in eligible],
                    eligible_pool=eligible,
                    memory_block=memory_block,
                )
                return

            # Mode 3: mention_only without @mention
            if effective_mode == "mention_only":
                names = ", ".join(f"@{m['name']}" for m in eligible)
                self._rt.fleet_store.append_group_message(
                    room_id,
                    sender_role="system",
                    sender_name="Hệ thống",
                    content=f"Phòng đang ở chế độ chỉ gọi theo @tag. Hãy dùng @all hoặc gắn thẻ: {names}.",
                )
                return

            # Mode 4: Group AI v3 — A2A Agent Cards -> DAG Wave Plan -> Shared Blackboard Execution -> Verification & Synthesis
            lead_machine = next((m for m in eligible if m["machine_id"] == lead_id), eligible[0])
            lead_name = str(lead_machine.get("name") or lead_id)
            lead_os = str(lead_machine.get("os") or "")

            if len(eligible) == 1:
                await self._dispatch_parallel(
                    room_id=room_id,
                    run_id=run_id,
                    engine=engine,
                    lead_id=lead_id,
                    assignments=[(lead_machine, cleaned_prompt)],
                    eligible_pool=eligible,
                    memory_block=memory_block,
                )
                return

            agent_cards = await self._fetch_agent_cards(eligible)
            roster_lines = "\n".join(
                format_agent_card_line(m, agent_cards.get(str(m["machine_id"])))
                for m in eligible
            )
            memory_section = (
                f"\nNgữ cảnh hội thoại gần nhất trong Group (Shared Memory):\n{memory_block}\n"
                if memory_block
                else ""
            )
            plan_prompt = (
                f"Bạn là TRƯỞNG NHÓM ({lead_name}) trong Phòng làm việc AI đa máy (Group AI v3).\n"
                f"Hồ sơ năng lực (Agent Cards) các máy đang ONLINE trong Group:\n{roster_lines}\n"
                f"{memory_section}\n"
                f"Yêu cầu mới của người dùng:\n{cleaned_prompt}\n\n"
                "Hãy lập kế hoạch DAG chia việc chính xác theo hệ điều hành và công cụ (tools) thực tế của từng máy "
                "(ví dụ build Windows/exe/iscc/pyinstaller giao máy Windows, iOS/macOS/xcode/pkgbuild giao máy macOS, "
                "Ubuntu/deb giao máy Linux; các bước độc lập để depends_on=[] để chạy song song, bước nào cần kết quả "
                "của bước trước thì ghi id vào depends_on để chạy ở đợt/wave tiếp theo).\n"
                "Trả về DUY NHẤT một khối JSON hợp lệ theo định dạng sau (không giải thích dài ngoài JSON):\n"
                "```json\n"
                '{"plan_summary": "Tóm tắt ngắn kế hoạch chia việc", '
                '"assignments": ['
                '{"id": "t1", "machine_id": "<id_máy>", "task": "<đầu việc cụ thể>", '
                '"depends_on": [], "verify_criteria": "<tiêu chí kiểm chứng hoàn thành>"}'
                "]}\n"
                "```"
            )
            plan_task_id = f"gt_{secrets.token_hex(5)}"
            self._rt.fleet_store.upsert_group_task(
                task_id=plan_task_id,
                room_id=room_id,
                run_id=run_id,
                machine_id=str(lead_machine["machine_id"]),
                machine_name=lead_name,
                machine_os=lead_os,
                assigned_prompt="Khảo sát năng lực & lập kế hoạch DAG",
                status="running",
            )
            self._emit_room_update(room_id, "planning")

            plan_raw = await self._execute_machine(lead_machine, room_id, engine, plan_prompt)
            self._rt.fleet_store.upsert_group_task(
                task_id=plan_task_id,
                room_id=room_id,
                run_id=run_id,
                machine_id=str(lead_machine["machine_id"]),
                machine_name=lead_name,
                machine_os=lead_os,
                status="done",
                result_preview="Đã lập kế hoạch DAG chia việc",
                finished=True,
            )

            eligible_by_id = {str(m["machine_id"]): m for m in eligible}
            parsed_plan = extract_lead_plan(plan_raw, set(eligible_by_id.keys()))
            if not parsed_plan:
                # Lead answered directly without needing sub-assignments
                self._rt.fleet_store.append_group_message(
                    room_id,
                    sender_role="lead",
                    sender_machine_id=str(lead_machine["machine_id"]),
                    sender_name=lead_name,
                    sender_os=lead_os,
                    content=plan_raw.strip() or "(Trưởng nhóm không trả về nội dung)",
                )
                return

            plan_summary, raw_assignments = parsed_plan
            waves = compute_dag_waves(raw_assignments)

            plan_lines = [
                f"🎯 **Kế hoạch chia việc DAG ({lead_name} · {len(waves)} đợt)**: "
                f"{plan_summary or 'Đang phân công phối hợp cho các máy:'}"
            ]
            for w_idx, wave_items in enumerate(waves, start=1):
                if len(waves) > 1:
                    plan_lines.append(f"**Đợt {w_idx}** ({'chạy song song' if len(wave_items) > 1 else 'tuần tự'}):")
                for item in wave_items:
                    target_m = eligible_by_id[item["machine_id"]]
                    dep_note = f" *(chờ {', '.join(item['depends_on'])})*" if item.get("depends_on") else ""
                    plan_lines.append(
                        f"• `[{item['id']}]` **@{target_m['name']}** ({target_m.get('os') or ''}){dep_note}: {item['task']}"
                    )

            self._rt.fleet_store.append_group_message(
                room_id,
                sender_role="lead",
                sender_machine_id=str(lead_machine["machine_id"]),
                sender_name=lead_name,
                sender_os=lead_os,
                content="\n".join(plan_lines),
                meta={
                    "kind": "plan",
                    "wave_count": len(waves),
                    "assignments": raw_assignments,
                    "agent_cards": {
                        mid: {
                            "os": c.get("os", ""),
                            "arch": c.get("arch", ""),
                            "engines": c.get("engines", []),
                            "tools": (c.get("tools") or [])[:10],
                        }
                        for mid, c in agent_cards.items()
                    },
                },
            )
            self._emit_room_update(room_id, "plan_posted")

            # Phase 2: Multi-Wave DAG Execution with Shared Blackboard Handoffs + Auto-Retry
            results = await self._dispatch_dag_waves(
                room_id=room_id,
                run_id=run_id,
                engine=engine,
                lead_id=str(lead_machine["machine_id"]),
                waves=waves,
                eligible_by_id=eligible_by_id,
                memory_block=memory_block,
                user_goal=cleaned_prompt,
            )

            # Phase 3: Lead verification & synthesis when multiple tasks or non-lead workers ran
            ran_non_lead = any(
                item["machine_id"] != lead_machine["machine_id"] for item in raw_assignments
            )
            if len(results) >= 2 or ran_non_lead:
                summary_blocks = "\n\n".join(
                    f"=== [{r['task_key']} · Đợt {r['wave']}] {r['machine']['name']} ({r['machine'].get('os') or ''}) "
                    f"[status={r['status']}, attempts={r['attempts']}] ===\n"
                    f"Tiêu chí kiểm chứng: {r['verify_criteria'] or 'Hoàn thành đúng yêu cầu'}\n"
                    f"Kết quả:\n{r['output'][:2500]}"
                    for r in results
                )
                synth_prompt = (
                    f"Bạn là TRƯỞNG NHÓM ({lead_name}). Các máy trong Group vừa hoàn thành chuỗi công việc DAG "
                    f"cho yêu cầu: \"{cleaned_prompt}\".\n\n{summary_blocks}\n\n"
                    "Hãy viết 1 báo cáo tổng kết ngắn gọn, rõ ràng bằng tiếng Việt:\n"
                    "1. Đối chiếu kết quả từng máy với tiêu chí kiểm chứng (đạt / chưa đạt).\n"
                    "2. Kết quả cuối cùng / đường dẫn tệp đầu ra (nếu có).\n"
                    "3. Cảnh báo hoặc bước tiếp theo nếu có máy lỗi."
                )
                synth_reply = await self._execute_machine(lead_machine, room_id, engine, synth_prompt)
                if synth_reply.strip():
                    self._rt.fleet_store.append_group_message(
                        room_id,
                        sender_role="lead",
                        sender_machine_id=str(lead_machine["machine_id"]),
                        sender_name=lead_name,
                        sender_os=lead_os,
                        content=f"📋 **Tổng kết từ {lead_name}**\n\n{synth_reply.strip()}",
                        meta={"kind": "summary", "wave_count": len(waves)},
                    )
                    self._emit_room_update(room_id, "summary_posted")

            done_cnt = sum(1 for r in results if r["status"] == "done")
            await self._rt.push_notifier.notify(
                module="agent",
                title=f"Nhóm AI \"{room['name']}\" đã hoàn thành",
                body=f"{done_cnt}/{len(results)} đầu việc ({len(waves)} đợt) đã xử lý xong.",
                event_key=f"group_done_{run_id}",
                deep_link="hqhub://open?module=agent",
                urgency="normal",
                tag=f"agent-group-{room_id}",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Group orchestrator error for room %s", room_id)
            self._rt.fleet_store.append_group_message(
                room_id,
                sender_role="system",
                sender_name="Hệ thống",
                content=f"⚠️ Lỗi điều phối Group: {exc}",
            )
        finally:
            self._rt.fleet_store.set_group_room_status(room_id, "idle")
            if self._active_runs.get(room_id) is asyncio.current_task():
                self._active_runs.pop(room_id, None)
            self._emit_room_update(room_id, "idle")

    def _find_fallback_peer(
        self,
        failed_machine: dict[str, Any],
        eligible_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        failed_id = str(failed_machine.get("machine_id") or "")
        failed_os = str(failed_machine.get("os") or "").strip().lower()
        for mid, cand in eligible_by_id.items():
            if mid == failed_id:
                continue
            cand_os = str(cand.get("os") or "").strip().lower()
            if failed_os and cand_os and (failed_os == cand_os or failed_os in cand_os or cand_os in failed_os):
                if cand.get("connected", False):
                    return cand
        return None

    async def _dispatch_dag_waves(
        self,
        *,
        room_id: str,
        run_id: str,
        engine: str,
        lead_id: str,
        waves: list[list[dict[str, Any]]],
        eligible_by_id: dict[str, dict[str, Any]],
        memory_block: str = "",
        user_goal: str = "",
    ) -> list[dict[str, Any]]:
        blackboard: dict[str, dict[str, Any]] = {}
        all_results: list[dict[str, Any]] = []

        for wave_idx, wave_items in enumerate(waves, start=1):
            async def _run_dag_item(item: dict[str, Any]) -> dict[str, Any]:
                task_key = str(item.get("id") or "t")
                target_mid = str(item["machine_id"])
                machine = eligible_by_id[target_mid]
                mname = str(machine.get("name") or target_mid)
                mos = str(machine.get("os") or "")
                base_task = str(item["task"])
                deps = list(item.get("depends_on") or [])
                verify = str(item.get("verify_criteria") or "")

                # Compose worker prompt with Shared Blackboard handoffs + Group memory
                prompt_parts: list[str] = []
                if user_goal:
                    prompt_parts.append(f"[Mục tiêu chung của Nhóm AI]: {user_goal}")
                if memory_block:
                    prompt_parts.append(f"[Ngữ cảnh gần đây trong Group]:\n{memory_block}")
                if deps:
                    handoff_blocks: list[str] = []
                    for dep_id in deps:
                        dep_res = blackboard.get(dep_id)
                        if dep_res:
                            handoff_blocks.append(
                                f"- Từ bước [{dep_id}] ({dep_res['machine']['name']}, status={dep_res['status']}):\n"
                                f"{dep_res['output'][:2200]}"
                            )
                    if handoff_blocks:
                        prompt_parts.append(
                            "[Kết quả bàn giao từ đợt trước (Shared Blackboard)]:\n"
                            + "\n\n".join(handoff_blocks)
                        )
                prompt_parts.append(f"[Đầu việc giao cho máy {mname} ({mos}) · Đợt {wave_idx}]:\n{base_task}")
                if verify:
                    prompt_parts.append(f"[Tiêu chí kiểm chứng bắt buộc]: {verify}")
                worker_prompt = "\n\n".join(prompt_parts)

                tid = f"gt_{secrets.token_hex(5)}"
                wave_tag = f"[Đợt {wave_idx}/{len(waves)}] " if len(waves) > 1 else ""
                self._rt.fleet_store.upsert_group_task(
                    task_id=tid,
                    room_id=room_id,
                    run_id=run_id,
                    machine_id=target_mid,
                    machine_name=mname,
                    machine_os=mos,
                    assigned_prompt=f"{wave_tag}{base_task}",
                    status="running",
                )
                self._emit_room_update(room_id, "task_started")

                last_preview_push = 0.0

                def _on_progress(partial_text: str) -> None:
                    nonlocal last_preview_push
                    now_m = time.monotonic()
                    if now_m - last_preview_push < self._LIVE_PREVIEW_INTERVAL_S:
                        return
                    last_preview_push = now_m
                    snippet = partial_text.strip()[-200:]
                    if snippet:
                        self._rt.fleet_store.upsert_group_task(
                            task_id=tid,
                            room_id=room_id,
                            run_id=run_id,
                            machine_id=target_mid,
                            machine_name=mname,
                            machine_os=mos,
                            status="running",
                            result_preview=f"{wave_tag}{snippet}"[:200],
                        )
                        self._emit_room_update(room_id, "task_progress")

                t0 = time.perf_counter()
                attempts = 0
                active_machine = machine
                last_error: Exception | None = None
                reply = ""

                for attempt in (1, 2):
                    attempts = attempt
                    attempt_prompt = worker_prompt
                    if attempt == 2:
                        attempt_prompt = (
                            worker_prompt
                            + "\n\n[Lưu ý hệ thống: Lần thực thi trước gặp gián đoạn hoặc chưa xuất kết quả. "
                            "Hãy thử lại cẩn thận và báo cáo kết quả rõ ràng.]"
                        )
                        self._rt.fleet_store.upsert_group_task(
                            task_id=tid,
                            room_id=room_id,
                            run_id=run_id,
                            machine_id=str(active_machine["machine_id"]),
                            machine_name=str(active_machine.get("name") or active_machine["machine_id"]),
                            machine_os=str(active_machine.get("os") or ""),
                            status="running",
                            result_preview=f"{wave_tag}Đang tự động thử lại (lần 2)...",
                        )
                        self._emit_room_update(room_id, "task_retry")
                        await asyncio.sleep(0.6 if self._custom_executor is not None else 1.5)

                    try:
                        reply = await self._execute_machine(
                            active_machine,
                            room_id,
                            engine,
                            attempt_prompt,
                            on_progress=_on_progress,
                        )
                        last_error = None
                        if not self._is_transient_or_empty_failure(reply):
                            break
                        if attempt == 1:
                            logger.info(
                                "Group task %s on %s returned empty/transient output; retrying once.",
                                task_key,
                                active_machine.get("machine_id"),
                            )
                    except asyncio.CancelledError:
                        self._rt.fleet_store.upsert_group_task(
                            task_id=tid,
                            room_id=room_id,
                            run_id=run_id,
                            machine_id=str(active_machine["machine_id"]),
                            machine_name=str(active_machine.get("name") or active_machine["machine_id"]),
                            machine_os=str(active_machine.get("os") or ""),
                            status="stopped",
                            finished=True,
                        )
                        raise
                    except Exception as exc:
                        last_error = exc
                        if attempt == 1:
                            logger.warning(
                                "Group task %s on %s failed (%s); attempting retry/fallback.",
                                task_key,
                                active_machine.get("machine_id"),
                                exc,
                            )
                            # If machine went offline, switch to a same-OS online peer if available
                            if "offline" in str(exc).lower() or "không online" in str(exc).lower():
                                peer = self._find_fallback_peer(active_machine, eligible_by_id)
                                if peer is not None:
                                    active_machine = peer

                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                final_mid = str(active_machine["machine_id"])
                final_name = str(active_machine.get("name") or final_mid)
                final_os = str(active_machine.get("os") or "")

                if last_error is not None:
                    err_text = f"Lỗi thực thi trên {final_name} (sau {attempts} lần thử): {last_error}"
                    self._rt.fleet_store.upsert_group_task(
                        task_id=tid,
                        room_id=room_id,
                        run_id=run_id,
                        machine_id=final_mid,
                        machine_name=final_name,
                        machine_os=final_os,
                        status="failed",
                        result_preview=f"{wave_tag}{err_text}"[:200],
                        finished=True,
                    )
                    self._rt.fleet_store.append_group_message(
                        room_id,
                        sender_role="agent",
                        sender_machine_id=final_mid,
                        sender_name=final_name,
                        sender_os=final_os,
                        content=f"⚠️ {err_text}",
                        meta={
                            "task_id": tid,
                            "task_key": task_key,
                            "wave": wave_idx,
                            "depends_on": deps,
                            "attempts": attempts,
                            "error": True,
                        },
                    )
                    self._emit_room_update(room_id, "task_failed")
                    return {
                        "task_key": task_key,
                        "wave": wave_idx,
                        "machine": active_machine,
                        "status": "failed",
                        "output": err_text,
                        "attempts": attempts,
                        "verify_criteria": verify,
                    }

                cleaned = reply.strip() or "(Máy đã hoàn tất nhưng không xuất nội dung văn bản)"
                self._rt.fleet_store.upsert_group_task(
                    task_id=tid,
                    room_id=room_id,
                    run_id=run_id,
                    machine_id=final_mid,
                    machine_name=final_name,
                    machine_os=final_os,
                    status="done",
                    result_preview=f"{wave_tag}{cleaned}"[:200],
                    finished=True,
                )
                self._rt.fleet_store.append_group_message(
                    room_id,
                    sender_role="lead" if final_mid == lead_id else "agent",
                    sender_machine_id=final_mid,
                    sender_name=final_name,
                    sender_os=final_os,
                    content=cleaned,
                    meta={
                        "task_id": tid,
                        "task_key": task_key,
                        "wave": wave_idx,
                        "depends_on": deps,
                        "attempts": attempts,
                        "elapsed_ms": elapsed_ms,
                    },
                )
                if final_mid != lead_id:
                    self._rt.fleet_store.record_dispatch_log(
                        source_machine_id=lead_id,
                        target_machine_id=final_mid,
                        action="group_task",
                        summary=base_task[:180],
                        status="done",
                        elapsed_ms=elapsed_ms,
                    )
                self._emit_room_update(room_id, "task_done")
                return {
                    "task_key": task_key,
                    "wave": wave_idx,
                    "machine": active_machine,
                    "status": "done",
                    "output": cleaned,
                    "attempts": attempts,
                    "verify_criteria": verify,
                }

            wave_results = await asyncio.gather(*[_run_dag_item(it) for it in wave_items])
            for res in wave_results:
                blackboard[res["task_key"]] = res
                all_results.append(res)

        return all_results

    async def _dispatch_parallel(
        self,
        *,
        room_id: str,
        run_id: str,
        engine: str,
        lead_id: str,
        assignments: list[tuple[dict[str, Any], str]],
        eligible_pool: list[dict[str, Any]] | None = None,
        memory_block: str = "",
    ) -> list[tuple[dict[str, Any], str, str]]:
        pool = {str(m["machine_id"]): m for m in (eligible_pool or [m for m, _ in assignments])}
        wave_items = [
            {
                "id": f"t{i + 1}",
                "machine_id": str(m["machine_id"]),
                "task": p,
                "depends_on": [],
                "verify_criteria": "",
            }
            for i, (m, p) in enumerate(assignments)
        ]
        results = await self._dispatch_dag_waves(
            room_id=room_id,
            run_id=run_id,
            engine=engine,
            lead_id=lead_id,
            waves=[wave_items],
            eligible_by_id=pool,
            memory_block=memory_block,
        )
        return [(r["machine"], r["status"], r["output"]) for r in results]

    async def _execute_machine(
        self,
        machine: dict[str, Any],
        room_id: str,
        engine: str,
        prompt: str,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> str:
        if self._custom_executor is not None:
            return await self._custom_executor(machine, room_id, engine, prompt)

        mid = str(machine.get("machine_id") or "")
        if mid == "hub" or machine.get("is_hub"):
            return await self._execute_local_hub(room_id, engine, prompt, on_progress=on_progress)
        return await self._execute_remote_spoke(mid, room_id, engine, prompt, on_progress=on_progress)

    async def _execute_local_hub(
        self,
        room_id: str,
        engine: str,
        prompt: str,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> str:
        eng = engine if engine in ("antigravity", "hermes", "harness", "hq") else "antigravity"
        adapter = self._rt.adapter_for(eng)
        key = (room_id, "hub")
        sid = self._room_machine_sessions.get(key)
        default_cwd = str(self._rt.config.workspace_roots[0]) if self._rt.config.workspace_roots else ""

        if not sid:
            created = await adapter.create_session(default_cwd, title=f"Group {room_id}")
            sess = created.get("session") or created
            sid = str(sess.get("session_id") or "")
            if not sid:
                raise RuntimeError("Không tạo được phiên cục bộ trên Hub.")
            self._room_machine_sessions[key] = sid
            self._rt.store.upsert_session(
                session_id=sid,
                engine=eng,
                title=f"Group {room_id}",
                cwd=default_cwd,
                status="idle",
                hidden=True,
                source="group",
            )

        start_seq = await self._rt.bus.latest_seq(sid)
        self._rt.store.upsert_session(
            session_id=sid,
            engine=eng,
            title="",
            cwd=default_cwd,
            status="running",
            hidden=True,
            source="group",
        )
        await adapter.start_prompt(sid, prompt, cwd=default_cwd)

        deltas: list[str] = []
        final_text = ""
        try:
            async for ev in self._rt.bus.subscribe(sid, after_seq=start_seq):
                if ev.type == "message.delta":
                    d = str(ev.data.get("delta") or "")
                    if d:
                        deltas.append(d)
                        if on_progress is not None:
                            on_progress("".join(deltas))
                elif ev.type == "message.final":
                    t = str(ev.data.get("text") or "")
                    if t:
                        final_text = t
                elif ev.type == "error":
                    msg = str(ev.data.get("message") or "")
                    if msg and not deltas and not final_text:
                        final_text = f"⚠️ {msg}"
                elif ev.type == "done":
                    break
        except asyncio.CancelledError:
            with suppress(Exception):
                await adapter.stop_session(sid)
            raise

        return ("".join(deltas).strip() or final_text.strip())

    async def _execute_remote_spoke(
        self,
        machine_id: str,
        room_id: str,
        engine: str,
        prompt: str,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> str:
        conn = self._rt.relay_hub.get(machine_id)
        if conn is None:
            raise RuntimeError(f"Máy '{machine_id}' hiện không online.")
        override_tok = conn.spoke_token or self._rt.config.api_token
        headers = {"Content-Type": "application/json"}

        key = (room_id, machine_id)
        sid = self._room_machine_sessions.get(key)
        effective_engine = engine
        remote_cwd = ""

        # Verify requested engine is actually available on the target spoke; auto-fallback if offline
        # (e.g., Windows spokes where Hermes API Server is not running while Antigravity ACP is online).
        st_eng, _, body_eng = await self._rt.relay_hub.forward_http(
            machine_id,
            method="GET",
            path="/v1/engines",
            query="",
            headers={},
            body=b"",
            timeout=12.0,
            override_bearer_token=override_tok,
        )
        if st_eng == 200 and body_eng:
            with suppress(Exception):
                eng_list = json.loads(body_eng.decode("utf-8")).get("engines") or []
                avail_map = {
                    str(e.get("id") or ""): bool(e.get("available"))
                    for e in eng_list
                    if isinstance(e, dict)
                }
                if avail_map and not avail_map.get(effective_engine, False):
                    for pref in ("hq", "antigravity", "harness", "hermes"):
                        if avail_map.get(pref, False):
                            effective_engine = pref
                            sid = None  # Don't reuse a session belonging to a different engine
                            break

        if not sid:
            st_ws, _, body_ws = await self._rt.relay_hub.forward_http(
                machine_id,
                method="GET",
                path="/v1/workspaces",
                query="",
                headers={},
                body=b"",
                timeout=20.0,
                override_bearer_token=override_tok,
            )
            if st_ws == 200 and body_ws:
                with suppress(Exception):
                    ws_list = json.loads(body_ws.decode("utf-8")).get("workspaces") or []
                    if ws_list:
                        remote_cwd = str(ws_list[0].get("path") or "")

            st_c, _, body_c = await self._rt.relay_hub.forward_http(
                machine_id,
                method="POST",
                path="/v1/sessions",
                query="",
                headers=headers,
                body=json.dumps({
                    "engine": effective_engine,
                    "cwd": remote_cwd,
                    "title": f"Group {room_id}",
                    "hidden": True,
                    "source": "group",
                }).encode("utf-8"),
                timeout=35.0,
                override_bearer_token=override_tok,
            )
            if st_c != 200:
                detail = body_c.decode("utf-8", "ignore")[:180] if body_c else ""
                raise RuntimeError(f"Không tạo được phiên {effective_engine} trên {machine_id} (HTTP {st_c}): {detail}")
            c_data = json.loads(body_c.decode("utf-8"))
            sess = c_data.get("session") or c_data
            sid = str(sess.get("session_id") or "")
            if not sid:
                raise RuntimeError(f"Máy {machine_id} không trả về session_id.")
            self._room_machine_sessions[key] = sid

        # Capture current seq before sending prompt
        after_seq = 0
        st_m0, _, body_m0 = await self._rt.relay_hub.forward_http(
            machine_id,
            method="GET",
            path=f"/v1/sessions/{effective_engine}/{sid}/messages",
            query="after_seq=0&include_history=false",
            headers={},
            body=b"",
            timeout=20.0,
            override_bearer_token=override_tok,
        )
        if st_m0 == 200 and body_m0:
            with suppress(Exception):
                after_seq = int(json.loads(body_m0.decode("utf-8")).get("latest_seq") or 0)

        st_p, _, body_p = await self._rt.relay_hub.forward_http(
            machine_id,
            method="POST",
            path=f"/v1/sessions/{effective_engine}/{sid}/prompt",
            query="",
            headers=headers,
            body=json.dumps({"prompt": prompt, "cwd": remote_cwd or None}).encode("utf-8"),
            timeout=45.0,
            override_bearer_token=override_tok,
        )
        if st_p != 200:
            raise RuntimeError(f"Lỗi gửi lệnh tới {machine_id} (HTTP {st_p}): {body_p.decode('utf-8', 'ignore')[:160]}")

        deltas: list[str] = []
        final_text = ""
        deadline = time.time() + 600.0
        try:
            while time.time() < deadline:
                await asyncio.sleep(1.5)
                st_m, _, body_m = await self._rt.relay_hub.forward_http(
                    machine_id,
                    method="GET",
                    path=f"/v1/sessions/{effective_engine}/{sid}/messages",
                    query=f"after_seq={after_seq}&include_history=false",
                    headers={},
                    body=b"",
                    timeout=25.0,
                    override_bearer_token=override_tok,
                )
                if st_m != 200 or not body_m:
                    continue
                m_data = json.loads(body_m.decode("utf-8"))
                done = False
                for ev in m_data.get("events") or []:
                    seq = int(ev.get("seq") or 0)
                    if seq > after_seq:
                        after_seq = seq
                    etype = str(ev.get("type") or "")
                    edata = ev.get("data") or {}
                    if etype == "message.delta":
                        d = str(edata.get("delta") or "")
                        if d:
                            deltas.append(d)
                            if on_progress is not None:
                                on_progress("".join(deltas))
                    elif etype == "message.final":
                        t = str(edata.get("text") or "")
                        if t:
                            final_text = t
                    elif etype == "error":
                        msg = str(edata.get("message") or "")
                        if msg and not deltas and not final_text:
                            final_text = f"⚠️ {msg}"
                    elif etype == "done":
                        done = True
                if done:
                    break
        except asyncio.CancelledError:
            with suppress(Exception):
                await self._rt.relay_hub.forward_http(
                    machine_id,
                    method="POST",
                    path=f"/v1/sessions/{effective_engine}/{sid}/stop",
                    query="",
                    headers={},
                    body=b"",
                    timeout=10.0,
                    override_bearer_token=override_tok,
                )
            raise

        return ("".join(deltas).strip() or final_text.strip())
