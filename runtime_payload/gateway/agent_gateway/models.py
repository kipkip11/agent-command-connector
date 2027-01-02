from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

EngineId = Literal["antigravity", "hermes", "harness", "hq", "muse"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ModelOption(BaseModel):
    id: str
    name: str
    group: str | None = None
    description: str | None = None


class ProfileOption(BaseModel):
    id: str
    name: str


class EngineStatus(BaseModel):
    id: EngineId
    name: str
    subtitle: str
    available: bool
    protocol: str
    details: str = ""
    account_email: str | None = None
    account_tier: str | None = None
    profiles: list[ProfileOption] = Field(default_factory=list)
    models: list[ModelOption] = Field(default_factory=list)


class QuotaBucket(BaseModel):
    id: str
    name: str
    window: str = ""
    remaining_fraction: float | None = None
    reset_time: str | None = None
    description: str = ""


class QuotaGroup(BaseModel):
    name: str
    description: str = ""
    buckets: list[QuotaBucket] = Field(default_factory=list)


class EngineQuotaSummary(BaseModel):
    engine: EngineId
    available: bool = False
    account_email: str | None = None
    account_tier: str | None = None
    groups: list[QuotaGroup] = Field(default_factory=list)
    token_usage: dict[str, Any] = Field(default_factory=dict)
    updated_at: str = Field(default_factory=utc_now_iso)
    error: str | None = None


class WorkspaceInfo(BaseModel):
    name: str
    path: str
    has_git: bool = False
    kind: str = "folder"


class SessionSummary(BaseModel):
    session_id: str
    engine: EngineId
    title: str
    cwd: str = ""
    profile: str | None = None
    model: str | None = None
    status: str = "idle"
    updated_at: str = Field(default_factory=utc_now_iso)
    active_run_id: str | None = None


class CreateSessionRequest(BaseModel):
    engine: EngineId
    cwd: str | None = None
    title: str | None = None
    profile: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None


class AttachmentRef(BaseModel):
    attachment_id: str = ""
    filename: str
    path: str
    mime_type: str = "application/octet-stream"
    size_bytes: int = 0
    is_image: bool = False
    url: str = ""


class SendPromptRequest(BaseModel):
    prompt: str = ""
    model: str | None = None
    reasoning_effort: str | None = None
    attachments: list[AttachmentRef] = Field(default_factory=list)


class HandoffSessionRequest(BaseModel):
    target_engine: EngineId
    target_model: str | None = None
    target_profile: str | None = None
    cwd: str | None = None
    source_profile: str | None = None
    reason: str = "manual"  # "manual" | "quota_exhausted"
    auto_continue: bool = False
    initial_prompt: str | None = None


class IdeHandoffRequest(BaseModel):
    target_engine: EngineId = "hq"
    target_model: str | None = None
    target_profile: str | None = None
    cwd: str | None = None
    source_session_id: str | None = None
    reason: str = "quota_exhausted"
    auto_continue: bool = False
    initial_prompt: str | None = None


class SteerRequest(BaseModel):
    text: str = Field(min_length=1)


class ApprovalReplyRequest(BaseModel):
    request_id: str
    choice: Literal["once", "session", "always", "deny"]


class ApprovalSettingsRequest(BaseModel):
    mode: Literal["auto", "auto_safe", "manual"]


class RenameMachineRequest(BaseModel):
    name: str = Field(default="", max_length=80)


class CreateAntigravityProfileRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class RenameAntigravityProfileRequest(BaseModel):
    name: str = Field(default="", max_length=60)


class CompleteAntigravityLoginRequest(BaseModel):
    flow_id: str = Field(min_length=1)
    code: str = Field(min_length=1, max_length=4096)


class CancelAntigravityLoginRequest(BaseModel):
    flow_id: str = Field(min_length=1)


class PendingApproval(BaseModel):
    request_id: str
    session_id: str
    engine: EngineId
    title: str
    command: str = ""
    description: str = ""
    choices: list[str] = Field(default_factory=lambda: ["once", "session", "deny"])
    created_at: str = Field(default_factory=utc_now_iso)


class StreamEvent(BaseModel):
    seq: int
    event_id: str
    session_id: str
    engine: EngineId
    type: str
    timestamp: str = Field(default_factory=utc_now_iso)
    data: dict[str, Any] = Field(default_factory=dict)


class SessionHistoryMessage(BaseModel):
    role: Literal["user", "assistant", "system", "tool"]
    content: str
    timestamp: str | None = None
    thought: str | None = None


class UserRegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=6, max_length=128)
    display_name: str = Field(default="", max_length=80)
    device_name: str = Field(default="", max_length=80)
    platform: str = Field(default="desktop", max_length=32)


class UserLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)
    device_name: str = Field(default="", max_length=80)
    platform: str = Field(default="desktop", max_length=32)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


class DeviceEnrollRequest(BaseModel):
    username: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=128)
    machine_id: str = Field(default="", max_length=80)
    machine_name: str = Field(default="", max_length=80)
    os: str = Field(default="", max_length=40)
    hostname: str = Field(default="", max_length=80)
    arch: str = Field(default="", max_length=32)


class AdminCreateUserRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=6, max_length=128)
    display_name: str = Field(default="", max_length=80)
    role: Literal["admin", "user"] = "user"


class AdminUpdateUserRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=80)
    role: Literal["admin", "user"] | None = None
    is_active: bool | None = None
    new_password: str | None = Field(default=None, max_length=128)


class AuthSettingsRequest(BaseModel):
    allow_self_register: bool


class SyncProfileRequest(BaseModel):
    active_machine_id: str | None = None
    active_session_id: str | None = None
    selected_engine: str | None = None
    tts_voice_id: str | None = None
    approval_mode: str | None = None
    theme_mode: str | None = None
    send_on_enter: bool | None = None
    host_aliases: dict[str, str] | None = None
