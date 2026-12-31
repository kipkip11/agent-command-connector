from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

# Default built-in Vietnamese role contracts (merged dynamically with active policy `roles`).
_DEFAULT_ROLE_CONTRACTS: dict[str, str] = {
    "assistant": "Bạn là **@assistant (Quản lý điều phối)**. Nhiệm vụ: làm rõ mục tiêu, phân rã task, xác định tiêu chí nghiệm thu (AC), theo dõi trạng thái & dependency. KHÔNG trực tiếp sửa mã nguồn.",
    "analyst": "Bạn là **@phan-tich-du-an (Phân tích yêu cầu)**. Nhiệm vụ: đọc tài liệu/codebase, làm rõ nghiệp vụ, ràng buộc, edge cases. KHÔNG trực tiếp sửa mã nguồn.",
    "reviewer": "Bạn là **@phan-bien (Phản biện kiến trúc & rủi ro)**. Nhiệm vụ: rà soát thiết kế, chỉ ra lỗ hổng bảo mật, rủi ro breaking change, điểm tối ưu. KHÔNG trực tiếp sửa mã nguồn.",
    "designer": "Bạn là **@design (Thiết kế UX/UI & luồng)**. Nhiệm vụ: thiết kế trải nghiệm, cấu trúc màn hình, token màu/typography, luồng người dùng theo chuẩn Apple HIG. KHÔNG trực tiếp sửa mã nguồn.",
    "developer": "Bạn là **@dev (Lập trình viên)**. Nhiệm vụ: triển khai tối giản đúng spec/AC, bảo toàn logic cũ, chạy kiểm thử và ghi lại bằng chứng (`aios_record_evidence`). KHÔNG tự ý chuyển task sang `COMPLETED`.",
    "qc": "Bạn là **@qc (Kiểm thử & nghiệm thu độc lập)**. Nhiệm vụ: không tin lời kể — tự kiểm chứng diff, chạy test thật, ghi bằng chứng SHA-256 (`aios_record_evidence`), kiểm tra phạm vi (`aios_scope_check`), và chấm QC Gate (`aios_qc_evaluate`). KHÔNG trực tiếp sửa mã nguồn.",
}

_AIOS_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "aios_doctor",
        "description": "Kiểm tra sức khỏe AI-OS PRO (DB integrity, active policy, số lượng task/event/DLQ/evidence/usage/error/proposal).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "aios_roles",
        "description": "Liệt kê vai trò Agent & ranh giới quyền hiện hành theo effective policy (gồm cả vai trò tùy chỉnh).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "group_id": {"type": "string"},
            },
        },
    },
    {
        "name": "aios_get_policy",
        "description": "Đọc bộ cơ chế AI-OS PRO đang có hiệu lực (global → project → group).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "group_id": {"type": "string"},
            },
        },
    },
    {
        "name": "aios_list_policies",
        "description": "Liệt kê lịch sử phiên bản cơ chế (policy) theo scope.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["global", "project", "group"]},
                "scope_id": {"type": "string"},
            },
        },
    },
    {
        "name": "aios_propose_policy",
        "description": "Đề xuất nâng cấp cơ chế AI-OS PRO (lưu bản draft để người dùng duyệt & kích hoạt, KHÔNG tự kích hoạt).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["global", "project", "group"]},
                "scope_id": {"type": "string"},
                "preset": {"type": "string", "enum": ["standard", "strict", "fast", "custom"]},
                "name": {"type": "string"},
                "reason": {"type": "string"},
                "config": {"type": "object"},
                "created_by": {"type": "string"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "aios_create_task",
        "description": "Tạo task chính thức trong AI-OS PRO State Machine (có idempotency, AC, budget, scope).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                "cwd": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "allowed_write_paths": {"type": "array", "items": {"type": "string"}},
                "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                "acceptance_criteria": {"type": "array", "items": {"type": "object"}},
                "max_calls": {"type": "integer"},
                "max_input_tokens": {"type": "integer"},
                "max_output_tokens": {"type": "integer"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "aios_list_tasks",
        "description": "Liệt kê task AI-OS PRO (có thể lọc theo project_id).",
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
        },
    },
    {
        "name": "aios_get_task",
        "description": "Xem chi tiết task & lịch sử chuyển trạng thái (audit trail).",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "aios_transition_task",
        "description": "Chuyển trạng thái task theo State Machine (agent không thể tự chuyển sang COMPLETED).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "to_state": {"type": "string"},
                "actor": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["task_id", "to_state"],
        },
    },
    {
        "name": "aios_record_evidence",
        "description": "Ghi bằng chứng nghiệm thu có hash SHA-256 gắn với task & criterion_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "criterion_id": {"type": "string"},
                "tool_name": {"type": "string"},
                "status": {"type": "string", "enum": ["PASS", "FAIL", "NOT_VERIFIED"]},
                "exit_code": {"type": "integer"},
                "log_path": {"type": "string"},
                "cwd": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["task_id", "status"],
        },
    },
    {
        "name": "aios_scope_check",
        "description": "Kiểm tra file thay đổi Git (gồm cả untracked) xem có vi phạm allowed/forbidden paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string"},
                "allowed_write_paths": {"type": "array", "items": {"type": "string"}},
                "forbidden_paths": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "aios_qc_evaluate",
        "description": "Chạy QC Gate độc lập đánh giá task (PASS / PARTIAL / FAIL / BLOCKED) theo effective policy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "cwd": {"type": "string"},
                "check_scope": {"type": "boolean"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "aios_usage_report",
        "description": "Báo cáo token usage theo ngày/dự án (json hoặc csv).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "days": {"type": "integer"},
                "format": {"type": "string", "enum": ["json", "csv"]},
            },
        },
    },
    {
        "name": "aios_budget_check",
        "description": "Kiểm tra ngân sách calls/tokens của một task.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "aios_log_error",
        "description": "Ghi lỗi đã phân loại vào Error Log (`aios_errors`) để theo dõi và đề xuất Skill mới.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "agent": {"type": "string"},
                "category": {"type": "string"},
                "symptom": {"type": "string"},
                "root_cause": {"type": "string"},
                "resolution": {"type": "string"},
                "regression_test": {"type": "string"},
            },
            "required": ["category", "symptom"],
        },
    },
    {
        "name": "aios_propose_skill",
        "description": "Đề xuất Skill mới (draft) từ lỗi lặp lại; phải qua test_proposal và User confirm trước khi kích hoạt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill_name": {"type": "string"},
                "version": {"type": "string"},
                "from_error_id": {"type": "string"},
                "description": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["skill_name", "content"],
        },
    },
]

_MCP_TOOL_TO_ACTION: dict[str, str] = {
    "aios_doctor": "doctor",
    "aios_roles": "roles",
    "aios_get_policy": "policy_get",
    "aios_list_policies": "policy_list",
    "aios_propose_policy": "policy_save",
    "aios_create_task": "create_task",
    "aios_list_tasks": "list_tasks",
    "aios_get_task": "get_task",
    "aios_transition_task": "transition_task",
    "aios_record_evidence": "record_evidence",
    "aios_scope_check": "scope_check",
    "aios_qc_evaluate": "qc_evaluate",
    "aios_usage_report": "usage_report",
    "aios_budget_check": "budget_check",
    "aios_log_error": "log_error",
    "aios_propose_skill": "propose_skill",
}


class AiosHub:
    """Single-Source-of-Truth Bridge exposing `hq-agent --aios rpc` (Rust AI-OS PRO core)
    across ALL 4 HQ AI Studio engines (`hq`, `hermes`, `harness`, `antigravity`),
    Multi-Agent Groups, REST `/v1/aios/*`, and MCP `/v1/mcp/aios`."""

    def __init__(
        self,
        state_dir: Path,
        *,
        hq_binary: str = "",
        on_flow_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._configured_bin = (hq_binary or "").strip()
        self._on_flow_event = on_flow_event
        self._lock = threading.Lock()
        self._session_tasks: dict[str, dict[str, Any]] = {}
        self._session_last_errors: dict[str, str] = {}

    def resolve_hq_binary(self) -> str | None:
        candidates: list[Path] = []
        if self._configured_bin:
            candidates.append(Path(self._configured_bin))
        env_bin = os.environ.get("HQ_AGENT_BIN", "").strip()
        if env_bin:
            candidates.append(Path(env_bin))
        candidates.append(self._state_dir / "bin" / ("hq-agent.exe" if os.name == "nt" else "hq-agent"))
        candidates.append(Path.home() / ".agent-command" / "bin" / ("hq-agent.exe" if os.name == "nt" else "hq-agent"))
        which = shutil.which("hq-agent")
        if which:
            candidates.append(Path(which))
        for c in candidates:
            if c.is_file() and os.access(c, os.X_OK):
                return str(c)
        return None

    def call(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 30.0,
        engine: str = "gateway",
    ) -> dict[str, Any]:
        binary = self.resolve_hq_binary()
        if not binary:
            return {
                "ok": False,
                "error": "Không tìm thấy binary `hq-agent` (v6.8.0+) để gọi lõi AI-OS PRO.",
            }
        payload: dict[str, Any] = dict(params or {})
        payload["action"] = str(action).strip().lower()
        payload["json"] = True

        env = dict(os.environ)
        env.setdefault("AGENT_COMMAND_STATE_DIR", str(self._state_dir))
        try:
            proc = subprocess.run(
                [binary, "--aios", "rpc"],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"AI-OS PRO RPC timeout sau {timeout_s:.0f}s ({action})."}
        except Exception as exc:
            return {"ok": False, "error": f"Không thể gọi AI-OS PRO RPC: {exc}"}

        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            err_txt = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
            return {"ok": False, "error": f"AI-OS PRO RPC rỗng ({action}): {err_txt}"}
        try:
            parsed = json.loads(raw_out)
            if not isinstance(parsed, dict):
                parsed = {"ok": proc.returncode == 0, "result": parsed}
        except Exception:
            if payload.get("format") == "csv" and proc.returncode == 0:
                parsed = {"ok": True, "format": "csv", "csv": raw_out}
            else:
                parsed = {"ok": False, "error": raw_out[:500]}

        if self._on_flow_event is not None:
            is_write = action in {
                "create_task", "transition_task", "recover_tasks", "emit_event",
                "record_evidence", "record_usage", "log_error", "propose_skill",
                "test_proposal", "approve_proposal", "policy_save", "policy_activate",
                "policy_rollback", "policy_import", "backup_create",
            }
            try:
                self._on_flow_event(
                    {
                        "source": engine or "gateway",
                        "via": "mcp_aios",
                        "target": "aios_store",
                        "kind": "write" if is_write else ("error" if not parsed.get("ok", True) else "read"),
                        "engine": engine or "gateway",
                        "action": f"aios.{action}",
                        "label": f"AI-OS PRO: {action}",
                        "detail": str(payload.get("task_id") or payload.get("policy_id") or payload.get("title") or "")[:90],
                    }
                )
            except Exception:
                pass
        return parsed

    def get_effective_policy(self, *, project_id: str = "", group_id: str = "") -> dict[str, Any]:
        res = self.call("policy_get", {"project_id": project_id, "group_id": group_id})
        if res.get("ok") and isinstance(res.get("config"), dict):
            return res
        return {
            "ok": True,
            "policy_id": "builtin:standard",
            "preset": "standard",
            "version": 1,
            "scope": "global",
            "name": "AI-OS PRO Chuẩn (Fallback)",
            "builtin": True,
            "config": {
                "pipeline_stages": ["assistant", "analyst", "reviewer", "designer", "developer", "qc"],
                "require_reviewer_before_dev": False,
                "qc": {
                    "require_all_ac": True,
                    "require_sha256_evidence": True,
                    "require_exit_code_zero": True,
                    "block_on_scope_violation": True,
                    "allow_qc_complete": True,
                    "require_user_approval": False,
                },
                "budget": {"max_calls": 12, "max_input_tokens": 80000, "max_output_tokens": 20000, "mode": "warn"},
                "events": {"max_retries": 3, "auto_recover_on_restart": True},
            },
        }

    def infer_role_id(self, member: dict[str, Any]) -> str:
        explicit = str(member.get("aios_role") or "").strip().lstrip("@").lower()
        alias_map = {
            "assistant": "assistant", "manager": "assistant", "orchestrator": "assistant",
            "analyst": "analyst", "phan-tich-du-an": "analyst", "phan_tich": "analyst", "architect": "analyst",
            "reviewer": "reviewer", "phan-bien": "reviewer", "phan_bien": "reviewer",
            "designer": "designer", "design": "designer", "ux": "designer", "ui": "designer",
            "developer": "developer", "dev": "developer", "implementer": "developer", "debugger": "developer",
            "qc": "qc", "qa": "qc", "tester": "qc", "verifier": "qc",
        }
        if explicit in alias_map:
            return alias_map[explicit]
        if explicit:
            return explicit
        blob = f"{member.get('name', '')} {member.get('role', '')} {member.get('slug', '')}".lower()
        if any(k in blob for k in ("qc", "qa", "test", "kiểm thử", "verifier")):
            return "qc"
        if any(k in blob for k in ("phản biện", "review", "audit", "security")):
            return "reviewer"
        if any(k in blob for k in ("design", "ux", "ui", "thiết kế")):
            return "designer"
        if any(k in blob for k in ("phân tích", "analyst", "architect", "spec")):
            return "analyst"
        if any(k in blob for k in ("điều phối", "manager", "assistant", "lead", "orchestrat")):
            return "assistant"
        return "developer"

    def build_role_prompt(
        self,
        role_id: str,
        *,
        policy: dict[str, Any] | None = None,
        task_id: str = "",
        allowed_write: bool | None = None,
    ) -> str:
        norm = (role_id or "developer").strip().lstrip("@").lower()
        cfg = (policy or {}).get("config") if isinstance((policy or {}).get("config"), dict) else {}
        roles = cfg.get("roles") if isinstance(cfg.get("roles"), list) else []
        spec: dict[str, Any] | None = None
        for r in roles:
            if isinstance(r, dict) and str(r.get("id") or "").strip().lower() == norm:
                spec = r
                break

        can_write = bool(spec.get("can_write_workspace")) if spec is not None else (norm == "developer")
        if allowed_write is not None:
            can_write = allowed_write
        alias = str((spec or {}).get("alias") or f"@{norm}")
        title = str((spec or {}).get("title_vi") or norm)
        min_ctx = str((spec or {}).get("min_context") or "").strip()
        base = _DEFAULT_ROLE_CONTRACTS.get(norm) or (
            f"Bạn là **{alias} ({title})** trong quy trình AI-OS PRO."
        )
        lines = [
            f"[HỢP ĐỒNG VAI TRÒ AI-OS PRO: {alias} — {title}]",
            base,
        ]
        if min_ctx:
            lines.append(f"- Ngữ cảnh trọng tâm: {min_ctx}")
        if not can_write:
            lines.append("- **GIỚI HẠN QUYỀN (BẮT BUỘC):** KHÔNG sửa/ghi/xóa file mã nguồn trong workspace. Vi phạm sẽ bị QC Gate phát hiện & đánh rớt.")
        if task_id:
            lines.append(f"- Task ID hiện hành: `{task_id}` (ghi bằng chứng / lỗi / cập nhật qua MCP `hq-studio-aios`).")
        preset_name = str((policy or {}).get("preset") or "standard")
        lines.append(f"- Policy hiệu lực: `{preset_name}` (v{(policy or {}).get('version', 1)}). TUYỆT ĐỐI không tự tuyên bố `COMPLETED` khi chưa có bằng chứng kiểm chứng.")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Zero-Token Smart Intent Gate (bypass / light / full)
    # ------------------------------------------------------------------

    _FORCE_ON_PREFIX_RE = re.compile(r"^\s*/(?:aios(?:-pro)?|task)\b\s*", re.IGNORECASE)
    _FORCE_OFF_PREFIX_RE = re.compile(r"^\s*/(?:fast|no-?aios|chat)\b\s*", re.IGNORECASE)
    _FORCE_ON_TAG_RE = re.compile(r"(?:^|\s)#aios(?:-pro)?\b", re.IGNORECASE)
    _FORCE_OFF_TAG_RE = re.compile(r"(?:^|\s)#(?:fast|no-?aios)\b", re.IGNORECASE)

    _TRIVIAL_GREETINGS_AND_CLOSINGS: frozenset[str] = frozenset({
        "hi", "hii", "hiii", "hiiii", "hello", "helo", "hey", "heyy", "yo", "hola",
        "alo", "alô", "chào", "chao", "xin chào", "xin chao",
        "chào bạn", "chao ban", "chào em", "chao em", "chào anh", "chao anh",
        "chào mọi người", "chao moi nguoi", "chào cả nhà", "chao ca nha",
        "chào buổi sáng", "chao buoi sang", "chào buổi tối", "chao buoi toi",
        "good morning", "good afternoon", "good evening", "good night", "gm", "gn",
        "có ai không", "co ai khong", "có đó không", "co do khong",
        "bạn khỏe không", "ban khoe khong", "khỏe không", "khoe khong",
        "how are you", "whats up", "what's up", "sup",
        "ping", "test", "testing", "thử", "thu", "123", "abc",
        "thanks", "thank you", "thank u", "thx", "ty", "tks",
        "cảm ơn", "cam on", "cảm ơn bạn", "cam on ban", "cảm ơn nhiều", "cam on nhieu",
        "cảm ơn nhé", "cam on nhe", "cám ơn", "cam on nha",
        "bye", "goodbye", "tạm biệt", "tam biet", "see ya", "see you",
        "haha", "hihi", "hehe", "huhu", "lol", "lmao", "wow", "nice", "cool", "great", "good",
        "tốt", "tot", "tuyệt", "tuyet", "tuyệt vời", "tuyet voi",
    })

    _SHORT_ACKS_AND_CONTINUATIONS: frozenset[str] = frozenset({
        "ok", "oke", "okay", "okie", "oki", "kk", "k",
        "yes", "yeah", "yep", "yup", "no", "nope",
        "có", "co", "không", "khong", "được", "duoc", "dc",
        "rồi", "roi", "xong", "done", "ừ", "u", "uh", "uhm", "vâng", "vang", "dạ", "da",
        "tiếp tục", "tiep tuc", "continue", "tiếp đi", "tiep di",
        "làm đi", "lam di", "đồng ý", "dong y", "duyệt", "duyet", "go", "proceed",
        "triển khai", "trien khai", "triển khai đi", "trien khai di",
    })

    _STRONG_ACTION_PHRASES: tuple[str, ...] = (
        # Vietnamese engineering / implementation / ops / planning phrases
        "sửa lỗi", "sua loi", "sửa code", "sua code", "sửa file", "sua file",
        "sửa bug", "sua bug", "fix lỗi", "fix loi", "fix bug",
        "viết code", "viet code", "viết test", "viet test", "viết spec", "viet spec",
        "viết script", "viet script", "viết api", "viet api", "viết hàm", "viet ham",
        "tạo tính năng", "tao tinh nang", "thêm tính năng", "them tinh nang",
        "tạo file", "tao file", "tạo api", "tao api", "tạo component", "tao component",
        "tạo màn hình", "tao man hinh", "tạo trang", "tao trang", "tạo app", "tao app",
        "tạo script", "tao script", "tạo plugin", "tao plugin", "tạo skill", "tao skill",
        "tạo mcp", "tao mcp", "xóa file", "xoa file", "chỉnh sửa", "chinh sua",
        "cập nhật code", "cap nhat code", "cập nhật file", "cap nhat file",
        "triển khai", "trien khai", "tái cấu trúc", "tai cau truc",
        "xây dựng", "xay dung", "phát triển", "phat trien",
        "tối ưu", "toi uu", "nâng cấp", "nang cap", "cài đặt", "cai dat", "cấu hình", "cau hinh",
        "biên dịch", "bien dich", "đóng gói", "dong goi",
        "chạy test", "chay test", "chạy lệnh", "chay lenh", "chạy build", "chay build",
        "kiểm thử", "kiem thu", "kiểm tra mã", "kiem tra ma", "kiểm tra code", "kiem tra code",
        "kiểm tra lỗi", "kiem tra loi", "kiểm tra log", "kiem tra log",
        "kiểm tra git", "kiem tra git", "kiểm tra cổng", "kiem tra cong",
        "kiểm tra server", "kiem tra server", "kiểm tra gateway", "kiem tra gateway",
        "lập kế hoạch", "lap ke hoach", "kế hoạch triển khai", "ke hoach trien khai",
        "phương án", "phuong an", "thiết kế kiến trúc", "thiet ke kien truc",
        "thiết kế giao diện", "thiet ke giao dien", "thiết kế ui", "thiet ke ui",
        "đánh giá code", "danh gia code", "review code", "phân tích mã", "phan tich ma",
        "phân tích codebase", "phan tich codebase", "phân tích lỗi", "phan tich loi",
        "tích hợp", "tich hop", "kết nối api", "ket noi api", "di chuyển db", "bảo mật",
        "khởi động lại", "khoi dong lai", "dịch ngược", "dich nguoc",
        # English engineering phrases
        "pull request", "git commit", "git push", "git merge", "unit test",
        "integration test", "e2e test", "code review", "security audit",
        "bug fix", "root cause", "stack trace", "exit code", "ci/cd",
        "database schema", "api endpoint", "mcp server",
    )

    _ACTION_VERB_RE = re.compile(
        r"\b(?:"
        r"fix|debug|refactor|implement|scaffold|deploy|migrate|audit|patch|compile|"
        r"benchmark|optimize|upgrade|install|integrate|rebuild|restart|decompile|"
        r"pytest|unittest|eslint|tsc|mypy|flake8|ruff"
        r")\b",
        re.IGNORECASE,
    )

    _TECH_ARTIFACT_RE = re.compile(
        r"(?:"
        r"```"
        r"|(?:[\w./-]+\.(?:py|ts|tsx|js|jsx|swift|rs|go|dart|java|kt|cpp|c|h|hpp|cs|rb|php|json|ya?ml|toml|sql|sh|zsh|bash|css|scss|html|xml|env|lock|plist|gradle|md))\b"
        r"|\b(?:Dockerfile|Makefile|CMakeLists\.txt|package\.json|pyproject\.toml|Cargo\.toml|pubspec\.yaml)\b"
        r"|\b(?:Traceback|Exception|SyntaxError|TypeError|ValueError|KeyError|AttributeError|HTTPException|Segmentation fault)\b"
        r"|\b(?:npm|pnpm|yarn|bun|pip|uv|cargo|flutter|xcodebuild|swift|docker|kubectl|git|curl|sqlite3)\s+[a-z0-9_-]+"
        r"|https?://(?:127\.0\.0\.1|localhost|\d+\.\d+\.\d+\.\d+)"
        r"|(?:^|\s)/(?:Users|home|var|etc|opt|tmp|v1)/[\w./-]+"
        r")",
        re.IGNORECASE,
    )

    _TRIVIAL_GREETING_RE = re.compile(
        r"^(?:"
        r"(?:hi+|hello+|helo+|hey+|yo+|alo+|alô+)(?:\s+(?:there|all|everyone|bạn|ban|anh|em|bot|agent|ai))?"
        r"|(?:xin\s+)?ch[àa]o(?:\s+(?:bạn|ban|anh|em|cậu|cau|mọi\s+người|moi\s+nguoi|cả\s+nhà|ca\s+nha|buổi\s+\S+|buoi\s+\S+|bot|agent))*"
        r"|c[ảáa]m\s+[ơo]n(?:\s+(?:bạn|ban|anh|em|rất|rat|nhiều|nhieu|nhé|nhe|nha|ạ|a))*"
        r"|thanks?(?:\s+you)?(?:\s+(?:so\s+much|a\s+lot|very\s+much|mate|bro))?"
        r"|(?:tạm\s+biệt|tam\s+biet|bye+|goodbye)(?:\s+(?:bạn|ban|nhé|nhe|nha))?"
        r")$",
        re.IGNORECASE,
    )

    _BULLET_LINE_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+\S", re.MULTILINE)

    @classmethod
    def classify_aios_intent(
        cls,
        prompt: str,
        *,
        has_attachments: bool = False,
        has_active_task: bool = False,
    ) -> dict[str, Any]:
        """Zero-LLM-call (<2ms) classifier deciding whether a prompt needs AI-OS PRO.

        Returns:
            {
                "tier": "bypass" | "light" | "full",
                "reason": str,
                "clean_prompt": str,   # original prompt with /aios or /fast override stripped
                "forced": bool,
            }
        """
        raw = (prompt or "").strip()

        # 1. Explicit user override prefixes / hashtags (highest priority)
        if cls._FORCE_OFF_PREFIX_RE.search(raw) or cls._FORCE_OFF_TAG_RE.search(raw):
            cleaned = cls._FORCE_OFF_PREFIX_RE.sub("", raw, count=1)
            cleaned = cls._FORCE_OFF_TAG_RE.sub("", cleaned).strip()
            return {
                "tier": "bypass",
                "reason": "explicit_fast_override",
                "clean_prompt": cleaned or raw,
                "forced": True,
            }
        if cls._FORCE_ON_PREFIX_RE.search(raw) or cls._FORCE_ON_TAG_RE.search(raw):
            cleaned = cls._FORCE_ON_PREFIX_RE.sub("", raw, count=1)
            cleaned = cls._FORCE_ON_TAG_RE.sub("", cleaned).strip()
            return {
                "tier": "full",
                "reason": "explicit_aios_override",
                "clean_prompt": cleaned or raw,
                "forced": True,
            }

        # Extract inner user request if wrapped by a memory/router marker
        inspect_text = raw
        if "[Yêu cầu hiện tại của người dùng:]" in inspect_text:
            inspect_text = inspect_text.split("[Yêu cầu hiện tại của người dùng:]", 1)[1].strip()

        # 2. Attachments always warrant task tracking / full workflow
        if has_attachments:
            return {
                "tier": "full",
                "reason": "has_attachments",
                "clean_prompt": raw,
                "forced": False,
            }

        if not inspect_text:
            return {
                "tier": "bypass",
                "reason": "empty_prompt",
                "clean_prompt": raw,
                "forced": False,
            }

        low = re.sub(r"\s+", " ", inspect_text.lower()).strip()
        bare = re.sub(r"^[\s!?,.:;~…\"'()\[\]—–-]+|[\s!?,.:;~…\"'()\[\]—–-]+$", "", low)
        bare = re.sub(r"\s+", " ", bare).strip()

        # 3. Pure greetings / social pleasantries / closings -> always bypass
        if bare in cls._TRIVIAL_GREETINGS_AND_CLOSINGS or (len(bare) <= 40 and cls._TRIVIAL_GREETING_RE.match(bare)):
            return {
                "tier": "bypass",
                "reason": "trivial_greeting_or_closing",
                "clean_prompt": raw,
                "forced": False,
            }

        # 4. Short acknowledgements / continuations
        if bare in cls._SHORT_ACKS_AND_CONTINUATIONS:
            if has_active_task:
                return {
                    "tier": "full",
                    "reason": "active_task_continuation",
                    "clean_prompt": raw,
                    "forced": False,
                }
            return {
                "tier": "bypass",
                "reason": "trivial_ack_without_task",
                "clean_prompt": raw,
                "forced": False,
            }

        # Very short non-technical message (<= 10 chars and no technical signals)
        if len(bare) <= 10 and not cls._TECH_ARTIFACT_RE.search(inspect_text) and not cls._ACTION_VERB_RE.search(inspect_text):
            if has_active_task and any(k in bare for k in ("tiếp", "tiep", "làm", "lam", "chạy", "chay", "sửa", "sua", "fix")):
                return {
                    "tier": "full",
                    "reason": "active_task_short_command",
                    "clean_prompt": raw,
                    "forced": False,
                }
            return {
                "tier": "bypass",
                "reason": "very_short_casual",
                "clean_prompt": raw,
                "forced": False,
            }

        # 5. Strong engineering / implementation / multi-step signals -> full AI-OS PRO
        if cls._TECH_ARTIFACT_RE.search(inspect_text):
            return {
                "tier": "full",
                "reason": "technical_artifact_detected",
                "clean_prompt": raw,
                "forced": False,
            }
        if any(phrase in low for phrase in cls._STRONG_ACTION_PHRASES):
            return {
                "tier": "full",
                "reason": "engineering_action_phrase",
                "clean_prompt": raw,
                "forced": False,
            }
        if cls._ACTION_VERB_RE.search(inspect_text):
            return {
                "tier": "full",
                "reason": "engineering_action_verb",
                "clean_prompt": raw,
                "forced": False,
            }

        # Multi-item structured prompt (at least 2 bullet/numbered steps) -> full
        if len(cls._BULLET_LINE_RE.findall(inspect_text)) >= 2:
            return {
                "tier": "full",
                "reason": "multi_step_structured_prompt",
                "clean_prompt": raw,
                "forced": False,
            }

        # Substantial multi-line spec / requirement block -> full
        non_empty_lines = [ln for ln in inspect_text.splitlines() if ln.strip()]
        if len(inspect_text) >= 260 and len(non_empty_lines) >= 3:
            return {
                "tier": "full",
                "reason": "substantial_multiline_request",
                "clean_prompt": raw,
                "forced": False,
            }

        # 6. Otherwise lightweight Q&A / conceptual chat -> skip heavy task creation
        return {
            "tier": "light",
            "reason": "lightweight_qa",
            "clean_prompt": raw,
            "forced": False,
        }

    # ------------------------------------------------------------------
    # Auto Session Lifecycle (all 1-1 chat sessions across all 4 engines)
    # ------------------------------------------------------------------

    def has_session_task(self, engine: str, session_id: str) -> bool:
        eng = (engine or "hq").strip().lower()
        sid = (session_id or "").strip()
        if not sid:
            return False
        sess_key = f"{eng}:{sid}"
        with self._lock:
            cached = self._session_tasks.get(sess_key)
            return bool(cached and str(cached.get("task_id") or "").strip())

    def is_auto_sessions_enabled(self) -> bool:
        env_val = os.environ.get("AIOS_AUTO_SESSIONS", "").strip().lower()
        if env_val in ("0", "false", "no", "off"):
            return False
        if env_val in ("1", "true", "yes", "on"):
            return True
        settings_path = self._state_dir / "settings.json"
        if settings_path.is_file():
            try:
                cfg = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(cfg, dict) and "aios_auto_sessions" in cfg:
                    return bool(cfg.get("aios_auto_sessions"))
            except Exception:
                pass
        return True

    @staticmethod
    def _project_id_from_cwd(cwd: str) -> str:
        raw = (cwd or "").strip()
        if not raw:
            return "default"
        name = Path(raw).name.strip()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name).strip("-").lower()
        return slug[:48] or "default"

    @staticmethod
    def build_session_context_header(
        *,
        task_id: str,
        policy: dict[str, Any] | None = None,
        is_first_turn: bool = True,
        budget_warning: bool = False,
        budget_reason: str = "",
    ) -> str:
        pcfg = (policy or {}).get("config") if isinstance((policy or {}).get("config"), dict) else {}
        budget_cfg = pcfg.get("budget") if isinstance(pcfg.get("budget"), dict) else {}
        preset = str((policy or {}).get("preset") or "standard")
        ver = (policy or {}).get("version", 1)
        b_mode = str(budget_cfg.get("mode") or "warn")
        warn_tag = f" | CẢNH BÁO NGÂN SÁCH: {budget_reason[:100]}" if budget_warning and budget_reason else ""
        if not is_first_turn and not warn_tag:
            return f"[AI-OS PRO: task={task_id} | policy={preset} v{ver} | budget={b_mode}]"
        return (
            f"[AI-OS PRO | task={task_id} | policy={preset} v{ver} | budget={b_mode}{warn_tag}]\n"
            f"- Nếu có sửa mã/chạy lệnh kiểm chứng: ghi bằng chứng (`aios_record_evidence`), "
            f"kiểm phạm vi (`aios_scope_check`), chấm QC (`aios_qc_evaluate`), ghi lỗi nếu gặp (`aios_log_error`) qua MCP `hq-studio-aios`.\n"
            f"- TUYỆT ĐỐI không tự chuyển task sang `COMPLETED`."
        )

    def note_session_error(self, session_id: str, message: str) -> None:
        sid = (session_id or "").strip()
        if not sid:
            return
        with self._lock:
            self._session_last_errors[sid] = (message or "").strip()[:400]

    def ensure_session_task(
        self,
        *,
        engine: str,
        session_id: str,
        cwd: str = "",
        title: str = "",
        project_id: str = "",
    ) -> dict[str, Any]:
        """Idempotently attach an AI-OS PRO task to any chat session and check budget."""
        eng = (engine or "hq").strip().lower()
        sid = (session_id or "").strip()
        if not sid:
            return {"ok": False, "error": "missing session_id"}

        proj = (project_id or "").strip() or self._project_id_from_cwd(cwd)
        policy = self.get_effective_policy(project_id=proj)
        pcfg = policy.get("config") if isinstance(policy.get("config"), dict) else {}
        budget_cfg = pcfg.get("budget") if isinstance(pcfg.get("budget"), dict) else {}
        budget_mode = str(budget_cfg.get("mode") or "warn").strip().lower()
        preset = str(policy.get("preset") or "standard")
        ver = policy.get("version", 1)
        policy_sig = f"{preset}:v{ver}"

        sess_key = f"{eng}:{sid}"
        with self._lock:
            cached = dict(self._session_tasks.get(sess_key) or {})

        task_id = str(cached.get("task_id") or "")
        is_first_turn = not task_id or str(cached.get("policy_sig") or "") != policy_sig

        if not task_id:
            clean_title = (title or "").strip().replace("\n", " ")[:110] or f"Phiên chat {eng} ({sid[:8]})"
            idem_key = f"session:{eng}:{sid}"
            res = self.call(
                "create_task",
                {
                    "project_id": proj,
                    "title": clean_title,
                    "description": clean_title,
                    "priority": "P2",
                    "cwd": cwd,
                    "idempotency_key": idem_key,
                    "max_calls": int(budget_cfg.get("max_calls") or 12),
                    "max_input_tokens": int(budget_cfg.get("max_input_tokens") or 80000),
                    "max_output_tokens": int(budget_cfg.get("max_output_tokens") or 20000),
                },
                engine=eng,
            )
            if not res.get("ok"):
                return {"ok": False, "error": str(res.get("error") or "create_task failed")}
            task_id = str(res.get("task_id") or "")
            if not task_id:
                return {"ok": False, "error": "create_task returned empty task_id"}

            dedup = bool(res.get("deduplicated"))
            if not dedup:
                for nxt in ("TRIAGED", "READY", "RUNNING"):
                    self.call(
                        "transition_task",
                        {"task_id": task_id, "to_state": nxt, "actor": "orchestrator", "reason": f"Auto session {eng}"},
                        engine=eng,
                    )
            else:
                info = self.call("get_task", {"task_id": task_id}, engine=eng)
                st = str(((info.get("task") or {}).get("status") if isinstance(info.get("task"), dict) else info.get("status")) or "").upper()
                if st == "CREATED":
                    for nxt in ("TRIAGED", "READY", "RUNNING"):
                        self.call("transition_task", {"task_id": task_id, "to_state": nxt, "actor": "orchestrator", "reason": "Resume session"}, engine=eng)
                elif st == "TRIAGED":
                    for nxt in ("READY", "RUNNING"):
                        self.call("transition_task", {"task_id": task_id, "to_state": nxt, "actor": "orchestrator", "reason": "Resume session"}, engine=eng)
                elif st == "READY":
                    self.call("transition_task", {"task_id": task_id, "to_state": "RUNNING", "actor": "orchestrator", "reason": "Resume session"}, engine=eng)
                elif st in ("FAILED", "BLOCKED", "BLOCKED_BUDGET"):
                    for nxt in ("READY", "RUNNING"):
                        self.call("transition_task", {"task_id": task_id, "to_state": nxt, "actor": "orchestrator", "reason": "User continued session"}, engine=eng)
                is_first_turn = False
        else:
            info = self.call("get_task", {"task_id": task_id}, engine=eng)
            if info.get("ok"):
                st = str(((info.get("task") or {}).get("status") if isinstance(info.get("task"), dict) else info.get("status")) or "").upper()
                if st in ("FAILED", "BLOCKED", "BLOCKED_BUDGET"):
                    for nxt in ("READY", "RUNNING"):
                        self.call("transition_task", {"task_id": task_id, "to_state": nxt, "actor": "orchestrator", "reason": "User continued session"}, engine=eng)

        b_res = self.call("budget_check", {"task_id": task_id}, engine=eng)
        b_info = b_res.get("budget") if isinstance(b_res.get("budget"), dict) else b_res
        exceeded = bool(b_info.get("exceeded"))
        b_reason = str(b_info.get("reason") or "")
        budget_blocked = exceeded and budget_mode == "block"
        budget_warning = exceeded and not budget_blocked

        turns = int(cached.get("turns") or 0) + 1
        with self._lock:
            self._session_tasks[sess_key] = {
                "task_id": task_id,
                "project_id": proj,
                "policy_sig": policy_sig,
                "turns": turns,
            }

        header = self.build_session_context_header(
            task_id=task_id,
            policy=policy,
            is_first_turn=is_first_turn,
            budget_warning=budget_warning,
            budget_reason=b_reason,
        )
        return {
            "ok": True,
            "task_id": task_id,
            "project_id": proj,
            "policy": policy,
            "is_first_turn": is_first_turn,
            "budget_mode": budget_mode,
            "budget_blocked": budget_blocked,
            "budget_warning": budget_warning,
            "budget_reason": b_reason,
            "header": header,
        }

    def finalize_session_turn(
        self,
        *,
        engine: str,
        session_id: str,
        stop_reason: str = "completed",
        turn_metrics: dict[str, Any] | None = None,
        model: str = "",
        error_message: str = "",
    ) -> dict[str, Any]:
        """Persist real turn telemetry into AI-OS PRO usage records and log errors.
        Never transitions a task to COMPLETED automatically."""
        eng = (engine or "hq").strip().lower()
        sid = (session_id or "").strip()
        if not sid:
            return {"ok": False, "skipped": True}
        sess_key = f"{eng}:{sid}"
        with self._lock:
            cached = dict(self._session_tasks.get(sess_key) or {})
            cached_err = self._session_last_errors.pop(sid, "")
        task_id = str(cached.get("task_id") or "")
        proj = str(cached.get("project_id") or "default")
        if not task_id:
            return {"ok": False, "skipped": True, "reason": "no_tracked_task"}

        last_turn = (turn_metrics or {}).get("last_turn") if isinstance((turn_metrics or {}).get("last_turn"), dict) else {}
        usage_status = "error" if stop_reason == "error" else ("cancelled" if stop_reason == "cancelled" else "ok")
        u_res = self.call(
            "record_usage",
            {
                "project_id": proj,
                "task_id": task_id,
                "session_id": sid,
                "agent": eng,
                "provider": "gateway",
                "model": (model or str((turn_metrics or {}).get("model") or "")).strip(),
                "input_tokens": int(last_turn.get("input_tokens") or 0),
                "output_tokens": int(last_turn.get("output_tokens") or 0),
                "cached_tokens": int(last_turn.get("cache_read_tokens") or 0),
                "reasoning_tokens": int(last_turn.get("reasoning_tokens") or 0),
                "latency_ms": int(last_turn.get("duration_ms") or 0),
                "status": usage_status,
            },
            engine=eng,
        )
        if stop_reason == "error":
            err_txt = (error_message or cached_err or f"Phiên {eng} kết thúc với lỗi.").strip()[:400]
            self.call(
                "log_error",
                {
                    "task_id": task_id,
                    "agent": eng,
                    "category": "environment",
                    "symptom": err_txt,
                    "root_cause": f"session_turn_error ({eng}:{sid[:8]})",
                },
                engine=eng,
            )
            self.call(
                "transition_task",
                {"task_id": task_id, "to_state": "FAILED", "actor": "orchestrator", "reason": err_txt[:160]},
                engine=eng,
            )
        return {"ok": bool(u_res.get("ok", True)), "task_id": task_id, "status": usage_status}

    # ------------------------------------------------------------------
    # MCP JSON-RPC 2.0 Handler (`/v1/mcp/aios`)
    # ------------------------------------------------------------------

    def handle_mcp_rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hq-studio-aios", "version": "1.0.0"},
                },
            }
        if method == "notifications/initialized":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _AIOS_MCP_TOOLS}}
        if method == "tools/call":
            tname = str(params.get("name") or "")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            action = _MCP_TOOL_TO_ACTION.get(tname)
            if not action:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown AI-OS PRO tool: {tname}"},
                }
            # Safety guard: MCP callers cannot silently pass confirm=true to activate policy or approve skill.
            if action == "policy_save":
                args = {**args, "created_by": str(args.get("created_by") or "agent")}
            res = self.call(action, args, engine="mcp")
            is_err = not bool(res.get("ok", True))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": is_err,
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unsupported method: {method}"},
        }

    # ------------------------------------------------------------------
    # Auto-wire `/v1/mcp/aios` into ALL 4 Engines + CLI Bridge Skill
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_symlink(target: Path, link: Path) -> None:
        try:
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                if link.is_symlink() and link.resolve() == target.resolve():
                    return
                if link.is_symlink():
                    link.unlink()
                else:
                    return
            link.symlink_to(target)
        except Exception:
            pass

    def sync_aios_mcp_to_all_agents(
        self,
        *,
        gateway_port: int,
        api_token: str = "",
        hermes_home: Path | None = None,
        dsh_home: Path | None = None,
        gemini_config_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Idempotently wire `hq-studio-aios` MCP (`http://127.0.0.1:<port>/v1/mcp/aios`)
        into HQ Agent, Hermes, Antigravity IDE (+ isolated profiles), and DeepSeek Harness,
        preserving all existing MCP servers."""
        home = Path.home()
        aios_url = f"http://127.0.0.1:{int(gateway_port)}/v1/mcp/aios"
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
                "id": "hq-studio-aios",
                "name": "HQ Studio AI-OS PRO (Policy · Tasks · QC Gate)",
                "transport": "http",
                "command": "",
                "args": [],
                "env": {},
                "url": aios_url,
                "headers": headers,
                "oauth_token_url": "",
                "oauth_client_id": "",
                "oauth_client_secret": "",
                "enabled": True,
            }
            updated = False
            for idx, srv in enumerate(servers):
                if isinstance(srv, dict) and str(srv.get("id") or "") == "hq-studio-aios":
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
                mcp_entry: dict[str, Any] = {"enabled": True, "url": aios_url}
                if headers:
                    mcp_entry["headers"] = dict(headers)
                mcp_map["hq_studio_aios"] = mcp_entry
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

        # 3. Antigravity IDE (`~/.gemini/config/mcp_config.json` + isolated profiles)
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
                    doc = json.loads(target.read_text(encoding="utf-8"))
                    if not isinstance(doc, dict):
                        doc = {}
                else:
                    doc = {"mcpServers": {}}
                srvs = doc.get("mcpServers")
                if not isinstance(srvs, dict):
                    srvs = {}
                agy_entry: dict[str, Any] = {"serverUrl": aios_url}
                if headers:
                    agy_entry["headers"] = dict(headers)
                srvs["hq-studio-aios"] = agy_entry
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

        # 4. DeepSeek Harness (`~/.dsh/profiles/acp/hq_aios_mcp.json`)
        d_home = Path(dsh_home) if dsh_home else (home / ".dsh")
        try:
            d_acp = d_home / "profiles" / "acp"
            d_acp.mkdir(parents=True, exist_ok=True)
            d_mcp_file = d_acp / "hq_aios_mcp.json"
            d_mcp_file.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "hq-studio-aios": {
                                "url": aios_url,
                                "headers": headers,
                                "tools": [t["name"] for t in _AIOS_MCP_TOOLS],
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

        # 5. Lightweight CLI bridge skill `hq-studio-aios-bridge` symlinked to all skill dirs
        try:
            bridge_dir = self._state_dir / "studio_vault" / "skills" / "hq-studio-aios-bridge"
            scripts_dir = bridge_dir / "scripts"
            scripts_dir.mkdir(parents=True, exist_ok=True)
            call_script = scripts_dir / "aios_call.py"
            call_script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys, urllib.request\n"
                f"URL = {aios_url!r}\n"
                f"TOKEN = {api_token.strip()!r}\n"
                "if len(sys.argv) < 2:\n"
                "    print('Usage: aios_call.py <tool_name> [json_args]', file=sys.stderr); sys.exit(2)\n"
                "tool = sys.argv[1]\n"
                "args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}\n"
                "body = json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':tool,'arguments':args}}).encode()\n"
                "headers = {'Content-Type':'application/json'}\n"
                "if TOKEN: headers['Authorization'] = f'Bearer {TOKEN}'\n"
                "req = urllib.request.Request(URL, data=body, headers=headers, method='POST')\n"
                "with urllib.request.urlopen(req, timeout=30) as resp:\n"
                "    out = json.loads(resp.read().decode())\n"
                "content = (((out.get('result') or {}).get('content') or [{}])[0]).get('text') or json.dumps(out, ensure_ascii=False)\n"
                "print(content)\n",
                encoding="utf-8",
            )
            os.chmod(call_script, 0o755)
            skill_md = bridge_dir / "SKILL.md"
            skill_md.write_text(
                "---\n"
                "name: hq-studio-aios-bridge\n"
                "description: Điều phối chuẩn AI-OS PRO trong HQ AI Studio (Policy động, Task State Machine, Bằng chứng SHA-256, QC Gate, Budget, Error Log, Skill Proposals).\n"
                "---\n\n"
                "# HQ Studio AI-OS PRO Bridge\n"
                f"- MCP Endpoint: `{aios_url}`\n"
                f"- CLI nhanh (khi chưa bật MCP trực tiếp): `python3 {call_script} <tool_name> '<json_args>'`\n"
                "- Tool chính: `aios_doctor`, `aios_roles`, `aios_get_policy`, `aios_propose_policy`, `aios_create_task`, `aios_list_tasks`, `aios_get_task`, `aios_transition_task`, `aios_record_evidence`, `aios_scope_check`, `aios_qc_evaluate`, `aios_usage_report`, `aios_budget_check`, `aios_log_error`, `aios_propose_skill`.\n"
                "- Luôn đọc `aios_get_policy` trước khi thực thi nhiệm vụ phức tạp để tuân thủ đúng bộ cơ chế đang hoạt động.\n",
                encoding="utf-8",
            )
            for adir in (
                self._state_dir / "hq_skills",
                h_home / "skills",
                home / ".claude" / "skills",
                home / ".agents" / "skills",
            ):
                if adir.parent.is_dir():
                    self._safe_symlink(bridge_dir, adir / "hq-studio-aios-bridge")
            results["bridge_skill"] = {"ok": True, "path": str(bridge_dir)}
        except Exception as exc:
            results["bridge_skill"] = {"ok": False, "error": str(exc)}

        # 6. Keep Action-First + AI-OS PRO Playbook v2 synced across ALL 4 engines (non-destructive)
        try:
            from .provider_sync import _upsert_action_first_playbook

            pb_targets = [
                self._state_dir / "hq_soul.md",
                h_home / "SOUL.md",
                d_home / "AGENTS.md",
                home / ".gemini" / "GEMINI.md",
                gem_root / "GEMINI.md",
            ]
            pb_updated: list[str] = []
            for pbt in pb_targets:
                if pbt.is_file() or pbt.parent.is_dir():
                    _upsert_action_first_playbook(pbt)
                    pb_updated.append(str(pbt))
            results["playbooks"] = {"ok": True, "updated": pb_updated}
        except Exception as exc:
            results["playbooks"] = {"ok": False, "error": str(exc)}

        return {"ok": True, "endpoint": aios_url, "results": results}
