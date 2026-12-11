"""Pydantic schemas for bots, workflows, actions, profiles, runs, and AI drafts."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ActionType(str, Enum):
    NAVIGATE = "navigate"
    FILL = "fill"
    CLICK = "click"
    WAIT_FOR = "wait_for"
    WAIT_FOR_MANUAL_OTP = "wait_for_manual_otp"
    DOWNLOAD = "download"
    VERIFY = "verify"
    # Phase 1 composable generic primitives
    LOGIN = "login"
    SELECT_OPTION = "select_option"
    CHECK = "check"
    EXTRACT_TEXT = "extract_text"
    WRITE_FILE = "write_file"
    SCROLL = "scroll"
    SWITCH_TAB = "switch_tab"
    # Phase 2 loops & visual export primitives
    CAPTURE_PDF = "capture_pdf"
    FOR_EACH = "for_each"
    # Phase 3 universal Playwright UI primitives
    PRESS_KEY = "press_key"
    HOVER = "hover"
    HANDLE_DIALOG = "handle_dialog"
    GO_BACK = "go_back"
    CLOSE_TAB = "close_tab"
    UPLOAD_FILE = "upload_file"


class WorkflowStatus(str, Enum):
    DRAFT = "draft"
    READY = "ready"


class RunStatus(str, Enum):
    RUNNING = "running"
    WAITING_FOR_OTP = "waiting_for_otp"
    NEEDS_INPUT = "needs_input"
    COMPLETED = "completed"
    PARTIAL = "partial"
    NO_NOTES = "no_notes"
    NOT_FOUND = "not_found"
    FAILED = "failed"


class StepOutcomeStatus(str, Enum):
    SUCCEEDED = "succeeded"
    SKIPPED = "skipped"
    WAITING_FOR_OTP = "waiting_for_otp"
    NEEDS_INPUT = "needs_input"
    FAILED = "failed"


class RowScopeSpec(BaseModel):
    """Verified row/container scoping rule for HTML tables and ARIA/AG-Grid portals."""

    model_config = ConfigDict(extra="forbid")

    table_selector: str = "table, [role='grid'], [role='table']"
    header_selector: str | None = None
    row_selector: str | None = None
    cell_selector: str | None = None
    table_headers_any: list[str] = Field(default_factory=list)
    match_column_headers: list[str] = Field(default_factory=list)
    match_value: str
    match_mode: Literal["exact", "contains"] = "exact"
    exclude_column_headers: list[str] = Field(default_factory=list)
    exclude_values: list[str] = Field(default_factory=list)
    action_column_headers: list[str] = Field(default_factory=list)
    fallback_any_cell: bool = False


class TargetSpec(BaseModel):
    """Locator binding for an element, optionally scoped to a frame, container, or verified row."""

    model_config = ConfigDict(extra="forbid")

    description: str
    selectors: list[str] = Field(default_factory=list)
    role: str | None = None
    name: str | None = None
    name_regex: str | None = None
    text: str | None = None
    text_regex: str | None = None
    placeholder: str | None = None
    label: str | None = None
    container_selector: str | None = None
    row_scope: RowScopeSpec | None = None
    frame_selector: str | None = None
    search_all_frames: bool = False
    pierce_shadow: bool = True
    visible_only: bool = True
    unresolved: bool = False
    resolution_note: str | None = None

    def has_locator(self) -> bool:
        return bool(
            self.selectors
            or self.role
            or self.text
            or self.text_regex
            or self.placeholder
            or self.label
        )


class ExpectedResult(BaseModel):
    """Post-action readiness/verification check required before advancing."""

    model_config = ConfigDict(extra="forbid")

    description: str
    target: TargetSpec | None = None
    url_contains: str | None = None
    wait_for_loaders: bool = True
    file_saved: bool = False


class PaginationSpec(BaseModel):
    """Pagination or container-scrolling strategy for for_each loops."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["none", "next_button", "scroll_container"] = "none"
    next_button: TargetSpec | None = None
    scroll_container: TargetSpec | None = None
    max_pages: int = Field(default=25, ge=1, le=200)


class LoopSpec(BaseModel):
    """Declarative specification for iterating over lists, cards, or table rows with checkpointing."""

    model_config = ConfigDict(extra="forbid")

    item_selector: str = Field(..., min_length=1)
    container_selector: str | None = None
    frame_selector: str | None = None
    search_all_frames: bool = False
    click_selector: str | None = None
    key_attribute: str | None = None
    key_selector: str | None = None
    pagination: PaginationSpec = Field(default_factory=PaginationSpec)
    max_items: int = Field(default=500, ge=1, le=5000)
    checkpoint_file: str | None = None
    on_empty_status: Literal["completed", "no_notes", "not_found"] = "completed"
    continue_on_item_error: bool = True


class WorkflowStep(BaseModel):
    """Single validated workflow step."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(..., min_length=1)
    action: ActionType
    params: dict[str, Any] = Field(default_factory=dict)
    target: TargetSpec | None = None
    expected_result: ExpectedResult
    timeout_ms: int = Field(default=60_000, gt=0)
    max_retries: int = Field(default=0, ge=0, le=3)
    adapter: str | None = None
    description: str = ""
    skip_if_visible: TargetSpec | None = None
    only_if_visible: TargetSpec | None = None
    save_as: str | None = Field(default=None, pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")
    loop: LoopSpec | None = None
    sub_steps: list[WorkflowStep] = Field(default_factory=list)


WorkflowStep.model_rebuild()


class WorkflowDefinition(BaseModel):
    """Versioned workflow definition for a bot."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    bot_id: str = Field(..., min_length=1, pattern=r"^[a-zA-Z0-9_-]+$")
    version: str = Field(..., min_length=1)
    status: WorkflowStatus = WorkflowStatus.DRAFT
    description: str = ""
    required_inputs: list[str] = Field(default_factory=list)
    steps: list[WorkflowStep] = Field(..., min_length=1)


class TimeoutSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    element_timeout_ms: int = Field(default=60_000, gt=0)
    navigation_timeout_ms: int = Field(default=120_000, gt=0)
    otp_timeout_ms: int = Field(default=300_000, gt=0)


class BatchConfig(BaseModel):
    """Declarative Excel batch settings for bots that process rows from a workbook."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    input_dir: str = r"C:\Users\c1755\Documents\auto_excel"
    prospect_column: str = "Prospect Name"
    download_root: str = r"C:\Users\c1755\Documents\auto_excel\downloads"
    output_root: str | None = None
    report_dir: str = r"C:\Users\c1755\Documents\auto_excel\reports"
    document_type: str = "Loss Runs"


class BotDefinition(BaseModel):
    """Declarative bot configuration (no secrets)."""

    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(..., min_length=1, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(..., min_length=1)
    description: str = ""
    website: str = Field(..., min_length=1)
    allowed_domains: list[str] = Field(..., min_length=1)
    workflow_file: str = Field(..., min_length=1)
    account_profile: str = Field(..., min_length=1)
    default_inputs: dict[str, str] = Field(default_factory=dict)
    batch: BatchConfig | None = None
    timeouts: TimeoutSettings = Field(default_factory=TimeoutSettings)
    headless: bool = False
    persist_session: bool = False
    is_demo: bool = False
    loader_selectors: list[str] = Field(default_factory=list)
    forbidden_action_labels: list[str] = Field(default_factory=list)
    allow_file_upload: bool = False

    @field_validator("allowed_domains")
    @classmethod
    def normalize_domains(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip().lower() for v in values if v and v.strip()]
        if not cleaned:
            raise ValueError("allowed_domains must contain at least one domain.")
        return cleaned


class AccountProfileSpec(BaseModel):
    """Non-secret connection profile mapping to local environment variable names."""

    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(..., min_length=1, pattern=r"^[a-zA-Z0-9_-]+$")
    description: str = ""
    portal_url_env: str | None = None
    default_portal_url: str | None = None
    username_env: str = Field(..., min_length=1)
    password_env: str = Field(..., min_length=1)
    allowed_bots: list[str] = Field(default_factory=list)


class ProfilesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profiles: dict[str, AccountProfileSpec] = Field(default_factory=dict)


class StepRecord(BaseModel):
    """Serializable audit entry for one step execution."""

    step_id: str
    step_name: str
    action: str
    status: StepOutcomeStatus
    started_at: str
    finished_at: str
    message: str = ""
    output_paths: list[str] = Field(default_factory=list)
    error: str | None = None


class RunRecord(BaseModel):
    """Serializable run record persisted under runtime/runs/<bot_id>/<run_id>/run.json."""

    run_id: str
    bot_id: str
    workflow_version: str
    workflow_file: str
    account_profile: str
    inputs: dict[str, str] = Field(default_factory=dict)
    status: RunStatus = RunStatus.RUNNING
    current_step_index: int = 0
    current_step_id: str | None = None
    completed_step_ids: list[str] = Field(default_factory=list)
    output_paths: list[str] = Field(default_factory=list)
    artifacts: dict[str, str] = Field(default_factory=dict)
    variables: dict[str, str] = Field(default_factory=dict)
    step_history: list[StepRecord] = Field(default_factory=list)
    error: str | None = None
    needs_input_message: str | None = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# ---------------------------------------------------------------------------
# OpenAI Responses API Structured Output Schema
# ---------------------------------------------------------------------------


class BuilderStepDraft(BaseModel):
    """Structured step model compatible with OpenAI strict JSON schema."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    action: Literal[
        "navigate",
        "fill",
        "click",
        "wait_for",
        "wait_for_manual_otp",
        "download",
        "verify",
        "login",
        "select_option",
        "check",
        "extract_text",
        "write_file",
        "scroll",
        "switch_tab",
        "capture_pdf",
        "for_each",
        "press_key",
        "hover",
        "handle_dialog",
        "go_back",
        "close_tab",
        "upload_file",
    ]
    description: str
    url: str | None = None
    value: str | None = None
    output_root_input: str | None = None
    params_json: str | None = None
    save_as: str | None = None
    target_description: str | None = None
    target_selectors: list[str] = Field(default_factory=list)
    target_role: str | None = None
    target_name: str | None = None
    target_name_regex: str | None = None
    target_text: str | None = None
    target_text_regex: str | None = None
    target_placeholder: str | None = None
    target_label: str | None = None
    target_container_selector: str | None = None
    target_row_scope_json: str | None = None
    target_search_all_frames: bool = False
    target_frame_selector: str | None = None
    target_pierce_shadow: bool = True
    target_unresolved: bool = False
    target_resolution_note: str | None = None
    skip_if_visible_text: str | None = None
    skip_if_visible_selector: str | None = None
    only_if_visible_selector: str | None = None
    only_if_visible_text: str | None = None
    expected_description: str
    expected_text: str | None = None
    expected_text_regex: str | None = None
    expected_selectors: list[str] = Field(default_factory=list)
    expected_url_contains: str | None = None
    expected_wait_for_loaders: bool = True
    expected_file_saved: bool = False
    timeout_ms: int = 60_000
    max_retries: int = 0
    adapter: str | None = None


class WorkflowBuilderOutput(BaseModel):
    """Structured output returned by the OpenAI workflow builder."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["draft_workflow", "needs_clarification"]
    summary: str
    required_inputs: list[str] = Field(default_factory=list)
    steps: list[BuilderStepDraft] = Field(default_factory=list)
    unresolved_items: list[str] = Field(default_factory=list)
    needs_micro_adapter: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
