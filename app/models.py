"""Pydantic models for API requests and responses."""

from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, SecretStr, field_validator, model_validator

# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


class ConnectRequest(BaseModel):
    """Request body for creating an SSH connection."""

    host: str = Field(..., min_length=1, description="Target hostname or IP")
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(..., min_length=1)
    password: SecretStr | None = Field(
        default=None,
        description="SSH password. Hidden from repr/model dumps.",
    )
    private_key: SecretStr | None = Field(
        default=None,
        description="Private SSH key content. Hidden from repr/model dumps.",
    )
    key_passphrase: SecretStr | None = Field(
        default=None,
        description="Private key passphrase. Hidden from repr/model dumps.",
    )
    reuse_existing: bool = Field(
        default=False,
        description=(
            "Reuse a live session only when caller identity, source IP, target, "
            "authentication method, and credential fingerprint all match exactly."
        ),
    )
    ephemeral: bool = Field(
        default=False,
        description=(
            "Mark session as ephemeral (transport-scoped). Ephemeral sessions "
            "use a shorter idle timeout and are not persisted across gateway restarts."
        ),
    )
    idle_timeout_seconds: int | None = Field(
        default=None,
        ge=60,
        le=86400,
        description=(
            "Requested idle timeout in seconds. May shorten but never extend "
            "the global session_timeout. Minimum 60s."
        ),
    )

    @model_validator(mode="after")
    def check_auth_method(self):
        if not self.password and not self.private_key:
            raise ValueError("Either password or private_key must be provided")
        return self

    @model_validator(mode="after")
    def check_ephemeral_contract(self):
        if self.ephemeral and self.reuse_existing:
            raise ValueError("ephemeral=True and reuse_existing=True are mutually exclusive")
        if self.idle_timeout_seconds is not None and not self.ephemeral:
            raise ValueError("idle_timeout_seconds requires ephemeral=True")
        return self

    def __repr__(self) -> str:
        return f"ConnectRequest(host={self.host!r}, port={self.port}, username={self.username!r})"

    def __str__(self) -> str:
        return self.__repr__()


class ConnectResponse(BaseModel):
    """Response after successful SSH connection."""

    session_id: str
    status: str = "connected"
    message: str = "SSH session established successfully"


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


class ExecuteRequest(BaseModel):
    """Request body for executing a command."""

    session_id: str = Field(..., min_length=1)
    command: str = Field(..., min_length=1, max_length=65536)
    timeout: int = Field(default=30, ge=1, le=3600)
    async_mode: bool = Field(
        default=False,
        description="Start command as an async background job instead of waiting for completion.",
    )
    submission_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description=(
            "Optional durable idempotency key for async submission. Repeating the "
            "same key with the same authenticated owner and execution payload "
            "returns the original job_id instead of launching a duplicate."
        ),
    )
    stdin: str = Field(
        default="",
        max_length=1_048_576,
        description=(
            "Data to write to the command's stdin before shutting down the "
            "write side, mirroring execute-argv's stdin support. Only "
            "honored when async_mode=True (job execution streams via "
            "execute_stream()); the synchronous path ignores it -- use "
            "execute-argv for a synchronous stdin-fed command."
        ),
    )
    redact_output: bool | None = Field(
        default=None,
        description="Override command output redaction for this request.",
    )
    redact_path_prefix: str | None = Field(
        default=None,
        max_length=4096,
        description=(
            "Absolute host path prefix (e.g. the caller's own project root) to "
            "strip from command/stdout/stderr/error_message when redaction is "
            "applied. Callers that embed an absolute path they already know "
            "into `command` (e.g. a generated script's own path) should set "
            "this so a later job_result() poll doesn't echo back host "
            "filesystem topology the caller never explicitly asked to see."
        ),
    )


class ExecuteResponse(BaseModel):
    """Response after command execution."""

    stdout: str = ""
    stderr: str = ""
    exit_code: int = -1
    duration: float = 0.0


class ExecuteArgvRequest(BaseModel):
    """Request body for executing an argv command with stdin."""

    session_id: str = Field(..., min_length=1)
    argv: list[str] = Field(..., min_length=1)
    stdin: str = Field(default="", max_length=1_048_576)
    timeout_s: int = Field(default=30, ge=1, le=3600)
    cwd: str | None = Field(default=None, max_length=1024)

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("argv must not be empty")
        total = 0
        for arg in v:
            if "\x00" in arg:
                raise ValueError("NUL byte not allowed in argv")
            total += len(arg.encode("utf-8"))
        if total > 65536:
            raise ValueError(f"Total argv UTF-8 length {total} exceeds 65536 bytes")
        return v

    @field_validator("stdin")
    @classmethod
    def validate_stdin_utf8(cls, v: str) -> str:
        try:
            v.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("stdin must be valid UTF-8") from exc
        return v


class ExecuteArgvResponse(BaseModel):
    """Response after argv command execution."""

    stdout: str = ""
    stderr: str = ""
    exit_code: int = -1
    duration: float = 0.0


class ExecuteDiagnosticRequest(BaseModel):
    """Request body for POST /api/ssh/execute-diagnostic (#1119).

    Diagnostic-only: argv is re-validated server-side against the SSOT
    diagnostic policy (app/diagnostic_policy.py) before execution. Caps
    mirror that validator: at most 8 argv entries / 4096 bytes total,
    timeout 1-10s, stdin always empty. ``cwd`` is not supported — the
    command runs in the session's current directory.
    """

    session_id: str = Field(..., min_length=1)
    argv: list[str] = Field(..., min_length=1, max_length=8)
    stdin: str = Field(default="", max_length=0)
    timeout_s: int = Field(default=5, ge=1, le=10)

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("argv must not be empty")
        total = 0
        for arg in v:
            if not arg:
                raise ValueError("argv entries must be non-empty strings")
            if "\x00" in arg:
                raise ValueError("NUL byte not allowed in argv")
            total += len(arg.encode("utf-8"))
        if total > 4096:
            raise ValueError(f"Total argv UTF-8 length {total} exceeds 4096 bytes")
        return v


class PrewarmRequest(ConnectRequest):
    """Request body for pre-warming an SSH session.

    Same body as ConnectRequest; the connection is established in the
    background so the caller gets the session_id immediately.
    """


class PrewarmResponse(BaseModel):
    """Response after scheduling a session pre-warm."""

    session_id: str
    status: str = "prewarming"
    message: str = "SSH session pre-warming in background"


# ---------------------------------------------------------------------------
# Session Management
# ---------------------------------------------------------------------------


class DisconnectRequest(BaseModel):
    """Request body for closing a session."""

    session_id: str = Field(..., min_length=1)


class DisconnectResponse(BaseModel):
    """Response after disconnecting."""

    status: str = "disconnected"
    message: str = "Session closed successfully"


class SessionInfo(BaseModel):
    """Information about an active session."""

    session_id: str
    host: str
    port: int
    username: str
    connected_at: str
    last_command_at: str | None = None
    idle_seconds: float = 0.0
    owner_type: str = "master"
    owner_name: str | None = None
    status: str = "active"
    created_at: str | None = None


class SessionsResponse(BaseModel):
    """Response with list of active sessions."""

    sessions: list[SessionInfo]
    count: int


class CommandTemplate(BaseModel):
    """Predefined SSH command template."""

    id: str
    name: str
    description: str
    command: str
    params: list[dict] = []


class TemplateRunRequest(BaseModel):
    """Request to execute a command template."""

    session_id: str = Field(..., min_length=1)
    template: str = Field(..., min_length=1)
    params: dict[str, str] = {}


class TemplateRunResponse(BaseModel):
    """Response after template execution."""

    stdout: str = ""
    stderr: str = ""
    exit_code: int = -1
    duration: float = 0.0


# ---------------------------------------------------------------------------
# Event Hooks
# ---------------------------------------------------------------------------


class EventHookCreate(BaseModel):
    url: HttpUrl = Field(...)
    events: list[str] = Field(..., min_length=1)
    session_id: str | None = None
    headers: dict[str, str] | None = None
    secret: str | None = None
    include_output: bool = False


class EventHookUpdate(BaseModel):
    url: HttpUrl | None = None
    events: list[str] | None = None
    session_id: str | None = None
    headers: dict[str, str] | None = None
    secret: str | None = None
    include_output: bool | None = None
    is_active: bool | None = None


class EventHookResponse(BaseModel):
    id: str
    url: str
    events: list[str]
    session_id: str | None = None
    include_output: bool = False
    is_active: bool = True
    created_at: str | None = None
    updated_at: str | None = None


class EventHookListResponse(BaseModel):
    hooks: list[EventHookResponse]
    count: int


class EventHookDeliveryResponse(BaseModel):
    delivery_id: str
    event_id: str
    hook_id: str
    event_type: str
    status: str
    attempts: int
    http_status: int | None = None
    last_error: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


class HealthComponentStatus(BaseModel):
    """Sanitized per-component health status."""

    status: str = "ok"
    required: bool = True
    failure_class: str | None = None
    reason: str | None = None  # bounded human-readable detail (optional)


class CommandPlaneHealth(BaseModel):
    """Execution-plane availability independent of authorization.

    'overloaded' means a bounded required probe timed out; it is not proof
    of CPU or runner saturation. Missing session IDs are scoped separately
    to /api/session/check and are never inferred from aggregate health.
    """

    state: Literal["ready", "starting", "overloaded", "unavailable", "unknown"] = "unknown"
    retry_after_s: int | None = Field(default=None, ge=1, le=60)
    failure_class: Literal["not_initialized", "timeout", "connect_error", "unavailable", "circuit_open"] | None = None
    build_sha: str = ""
    started_at: str = ""


class HealthResponse(BaseModel):
    """Health check response."""

    status: str = "ok"
    redis: bool = False
    persistent_sessions: bool = False
    postgres: bool = False  # deprecated — use persistent_sessions
    ready: bool = False
    api_key_configured: bool = False
    ssh_server_reachable: bool = False
    build_sha: str = ""
    build_time: str = ""
    started_at: str = ""
    version: str = ""
    gateway_workers: int = 1
    components: dict[str, HealthComponentStatus] = Field(default_factory=dict)
    command_plane: CommandPlaneHealth = Field(default_factory=CommandPlaneHealth)


class AuthCheckResponse(BaseModel):
    """Response for GET /api/auth/check."""

    valid: bool
    auth_mode: str | None = None
    key_name: str | None = None
    hint: str | None = None


class SessionCheckRequest(BaseModel):
    """Request body for POST /api/session/check."""

    session_id: str = Field(..., min_length=1)


class SessionCheckResponse(BaseModel):
    """Response for POST /api/session/check."""

    valid: bool
    session_id: str | None = None
    status: str | None = None
    code: str | None = None
    hint: str | None = None


class CapabilitiesResponse(BaseModel):
    """API capabilities / environment information."""

    version: str
    version_source: str
    auth_mode: str
    session_timeout: int
    cleanup_interval: int
    ssh_default_timeout: int
    max_sessions_per_ip: int
    rate_limit_requests: int
    rate_limit_window: int
    server_count: int
    agent_token_enabled: bool
    agent_token_ttl: int
    hint: str = ""


class AgentTokenRequest(BaseModel):
    """Request body for creating an agent token."""

    name: str = Field(default="agent", min_length=1, description="Token name")
    ttl_seconds: int = Field(default=3600, ge=60, le=86400, description="Token TTL")
    scopes: list[str] = Field(
        default_factory=lambda: ["ssh:connect", "ssh:execute"],
        description="Allowed scopes for this agent token",
    )
    role: str | None = Field(
        default=None,
        description="RBAC role (admin/operator/viewer/custom). When set, "
        "permissions override the scope list for endpoint access.",
    )
    labels: list[str] = Field(
        default_factory=list,
        description="Tenant labels (resource group) inherited by sessions created with this token",
    )


class AgentTokenRefreshRequest(BaseModel):
    """Request body for refreshing an agent token."""

    token: str = Field(..., min_length=1, description="Existing token to refresh")
    ttl_seconds: int = Field(default=3600, ge=60, le=86400, description="New token TTL")


class AgentTokenResponse(BaseModel):
    """Response after agent token generation."""

    token: str
    ttl: int
    expires_at: str
    scopes: list[str] = Field(default_factory=list)
    role: str | None = Field(default=None, description="Resolved RBAC role")
    labels: list[str] = Field(default_factory=list, description="Tenant labels")
    message: str = "Agent token generated"


class AgentTokenRefreshResponse(BaseModel):
    """Response after agent token refresh."""

    token: str
    ttl: int
    expires_at: str
    scopes: list[str] = Field(default_factory=list)
    message: str = "Agent token refreshed"


# ---------------------------------------------------------------------------
# Error
# ---------------------------------------------------------------------------


class ErrorResponse(BaseModel):
    """Error response."""

    detail: str
    error_type: str | None = None


class ValidationFieldItem(BaseModel):
    field: str
    error: str
    type: str


class ValidationDetail(BaseModel):
    message: str
    errors: list[ValidationFieldItem]
    total_errors: int


class ValidationErrorResponse(BaseModel):
    detail: ValidationDetail


# ---------------------------------------------------------------------------
# Session Configuration
# ---------------------------------------------------------------------------


class SessionTimeoutRequest(BaseModel):
    """Request to update session timeout."""

    timeout: int = Field(..., ge=60, le=86400, description="Session timeout in seconds (60-86400)")


class SessionTimeoutResponse(BaseModel):
    """Response after updating session timeout."""

    timeout: int
    previous_timeout: int
    message: str = "Session timeout updated successfully"


class SessionConfigResponse(BaseModel):
    """Current session configuration."""

    session_timeout: int
    cleanup_interval: int
    max_sessions_per_ip: int
    active_sessions: int


# ---------------------------------------------------------------------------
# Background Jobs
# ---------------------------------------------------------------------------


class JobRunRequest(BaseModel):
    """Request to start a background job."""

    session_id: str = Field(..., min_length=1)
    command: str = Field(..., min_length=1)
    timeout: int = Field(default=3600, ge=1, le=7200)


class JobRunResponse(BaseModel):
    """Response after starting a background job."""

    job_id: str
    status: str = "pending"
    message: str = "Job started"


class JobStatusResponse(BaseModel):
    """Job status response."""

    job_id: str
    status: str
    progress: dict = Field(default_factory=dict)
    duration: float | None = None


class JobResultResponse(BaseModel):
    """Full job result response."""

    job_id: str
    session_id: str
    command: str
    status: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    created_at: float
    started_at: float | None = None
    completed_at: float | None = None
    duration: float | None = None
    error_message: str | None = None
    progress: dict = Field(default_factory=dict)


class JobListResponse(BaseModel):
    """List of jobs response."""

    jobs: list[JobResultResponse]
    count: int


class JobWaitResponse(BaseModel):
    """Long-poll wait response."""

    job_id: str
    status: str
    wait_timed_out: bool = False
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    created_at: float | None = None
    started_at: float | None = None
    completed_at: float | None = None
    duration: float | None = None
    error_message: str | None = None
    owner_id: str = ""


# ---------------------------------------------------------------------------
# File Edit
# ---------------------------------------------------------------------------


class EditOperation(BaseModel):
    """Single file edit operation."""

    type: str = Field(..., pattern="^(replace|insert_after|insert_before|delete|append|create)$")
    old: str | None = Field(default=None)
    new: str | None = Field(default=None)
    after: str | None = Field(default=None)
    before: str | None = Field(default=None)
    text: str | None = Field(default=None)
    count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_fields(self):
        if self.type == "replace" and self.old is None:
            raise ValueError("replace requires 'old'")
        if self.type == "insert_after" and self.after is None:
            raise ValueError("insert_after requires 'after'")
        if self.type == "insert_before" and self.before is None:
            raise ValueError("insert_before requires 'before'")
        if self.type == "create" and self.text is None:
            raise ValueError("create requires 'text'")
        if self.type == "append" and self.text is None:
            raise ValueError("append requires 'text'")
        return self


class FileEditRequest(BaseModel):
    """Request to edit a remote file."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    operations: list[EditOperation] = Field(..., min_length=1)


class FileEditResponse(BaseModel):
    """Response after editing a file."""

    path: str
    operations_applied: int
    changed: bool
    success: bool = True


class FileReadRequest(BaseModel):
    """Request to read a remote file."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


class FileReadResponse(BaseModel):
    """Response with file content."""

    path: str
    content: str


class PatchApplyRequest(BaseModel):
    """Request to apply a patch."""

    session_id: str = Field(..., min_length=1)
    patch: str = Field(..., min_length=1)
    strip: int = Field(default=0, ge=0)


class PatchApplyResponse(BaseModel):
    """Response after applying a patch."""

    success: bool = True
    output: str


class ProjectPatchApplyRequest(BaseModel):
    """Request to apply a unified diff patch to project files."""

    session_id: str = Field(..., min_length=1)
    project: str = Field(..., min_length=1)
    patch: str = Field(..., min_length=1, max_length=1_048_576)
    expected_hashes: dict[str, str] = Field(default_factory=dict)
    strip: int = Field(default=1, ge=0)
    dry_run: bool = Field(default=False)


class ProjectPatchFileResult(BaseModel):
    """Result of applying patch to a single file."""

    path: str
    status: str  # "applied", "skipped", "failed"
    hunks_applied: int = 0
    error: str | None = None


class ProjectPatchApplyResponse(BaseModel):
    """Response after applying a unified diff patch."""

    success: bool = True
    files_applied: int = 0
    files_failed: int = 0
    hunks_applied: int = 0
    preview: str | None = None
    errors: list[ProjectPatchFileResult] = Field(default_factory=list)
    files: list[ProjectPatchFileResult] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Context Management
# ---------------------------------------------------------------------------


class ContextCreateRequest(BaseModel):
    """Request to create a development context."""

    session_id: str = Field(..., min_length=1)
    name: str | None = Field(
        default=None,
        min_length=1,
        description="Context name (e.g., 'gateway_refactor'). Auto-generated if not provided.",
    )
    path: str = Field(..., min_length=1, description="Working directory path")
    branch: str | None = Field(default=None, description="Git branch to checkout/create")
    auto_commit: bool = Field(default=False, description="Auto-commit on successful edits")
    auto_validate: bool = Field(default=False, description="Auto-run mypy+tests after edits")


class GitInfoResponse(BaseModel):
    """Git repository information."""

    status: str
    branch: str | None = None
    has_changes: bool = False
    last_commit: str | None = None
    remote_url: str | None = None
    message: str = ""
    can_commit: bool = False


class TabStateResponse(BaseModel):
    """Tab (open file) state."""

    path: str
    active: bool
    cursor: dict = Field(default_factory=dict)
    scroll_position: int = 0
    view_mode: str = "text"


class SmartContextStateResponse(BaseModel):
    """Smart context state."""

    tabs: list[TabStateResponse]
    active_tab: str | None = None
    command_history: list[dict] = Field(default_factory=list)
    search_history: list[dict] = Field(default_factory=list)
    bookmarks: list[dict] = Field(default_factory=list)
    last_edited_file: str | None = None
    clipboard_size: int = 0


class ContextResponse(BaseModel):
    """Response with context information."""

    context_id: str
    name: str
    path: str
    session_id: str
    branch: str | None = None
    git: GitInfoResponse
    auto_commit: bool = False
    auto_validate: bool = False
    files_opened: list[str] = Field(default_factory=list)
    smart_state: SmartContextStateResponse
    created_at: float
    message: str


class ContextListResponse(BaseModel):
    """Response with list of contexts."""

    contexts: list[ContextResponse]
    count: int


class ContextActionRequest(BaseModel):
    """Request for context action."""

    context_id: str = Field(..., min_length=1)


class GitInitRequest(BaseModel):
    """Request to initialize git repository."""

    context_id: str = Field(..., min_length=1)
    remote_url: str | None = Field(default=None, description="Remote repository URL")


class GitCommitRequest(BaseModel):
    """Request to create a git commit."""

    context_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    files: list[str] | None = Field(default=None, description="Specific files to commit")


class GitPushRequest(BaseModel):
    """Request to push committed changes to a remote."""

    context_id: str = Field(..., min_length=1)
    remote: str = Field(default="origin", min_length=1)
    branch: str | None = Field(
        default=None, description="Branch to push; defaults to current branch"
    )


class GitActionResponse(BaseModel):
    """Response for git actions."""

    success: bool
    message: str
    error: str | None = None
    hash: str | None = None


class GitStatusResponse(BaseModel):
    """Git status response."""

    branch: str
    clean: bool
    modified: list[str] = []
    staged: list[str] = []
    untracked: list[str] = []
    ahead: int = 0
    behind: int = 0


class GitDiffRequest(BaseModel):
    """Request to get git diff."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(default=".", min_length=1)
    cached: bool = Field(default=False, description="Show staged diff")


class GitDiffResponse(BaseModel):
    """Git diff response."""

    path: str
    diff: str
    files_changed: int = 0


class ScaffoldRequest(BaseModel):
    """Request to scaffold a Python class with tests."""

    session_id: str = Field(..., min_length=1)
    module_path: str = Field(..., min_length=1, description="Directory path, e.g. app/services")
    class_name: str = Field(..., min_length=1, pattern="^[A-Z][a-zA-Z0-9_]*$")
    methods: list[str] = Field(default_factory=list, description="Method names to generate")
    include_test: bool = Field(default=True)


class ScaffoldResponse(BaseModel):
    """Response after scaffolding."""

    success: bool = True
    files_created: list[str]
    message: str


class FileEditWithContextRequest(BaseModel):
    """Request to edit a file with context awareness."""

    context_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    operations: list[EditOperation] = Field(..., min_length=1)
    run_validation: bool = Field(default=False, description="Run validation after edit")
    commit_message: str | None = Field(default=None, description="Auto-commit message")


class ValidationStepResult(BaseModel):
    """Result of a single validation step."""

    name: str
    status: str
    output: str = ""
    errors: int = 0
    warnings: int = 0
    duration: float = 0.0


class ValidationReportResponse(BaseModel):
    """Full validation report."""

    overall_status: str
    summary: str
    total_duration: float
    can_commit: bool
    steps: list[ValidationStepResult]


class ValidateRequest(BaseModel):
    """Request to run validation."""

    context_id: str = Field(..., min_length=1)
    run_mypy: bool = Field(default=True)
    run_tests: bool = Field(default=True)


# ---------------------------------------------------------------------------
# Smart Context
# ---------------------------------------------------------------------------


class OpenFileRequest(BaseModel):
    """Request to open file in smart context."""

    context_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


class CloseFileRequest(BaseModel):
    """Request to close file in smart context."""

    context_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


class UpdateCursorRequest(BaseModel):
    """Request to update cursor position."""

    context_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    line: int = Field(..., ge=1)
    column: int = Field(default=1, ge=1)


class AddCommandRequest(BaseModel):
    """Request to add command to history."""

    context_id: str = Field(..., min_length=1)
    command: str = Field(..., min_length=1)
    directory: str = Field(default="")


class AddSearchRequest(BaseModel):
    """Request to add search query."""

    context_id: str = Field(..., min_length=1)
    query: str = Field(..., min_length=1)
    path: str = Field(default="")
    replace_with: str = Field(default="")


class AddBookmarkRequest(BaseModel):
    """Request to add bookmark."""

    context_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    line: int = Field(..., ge=1)
    note: str = Field(default="")


class RemoveBookmarkRequest(BaseModel):
    """Request to remove bookmark."""

    context_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    line: int = Field(..., ge=1)


# ---------------------------------------------------------------------------
# Batch Operations
# ---------------------------------------------------------------------------


class BatchOperation(BaseModel):
    """Single batch operation."""

    type: str = Field(..., pattern="^(read|edit|create|delete|rename|copy|execute)$")
    path: str = Field(default="", description="File path (relative to context path)")
    operations: list[EditOperation] = Field(
        default_factory=list, description="Edit operations (for type=edit)"
    )
    content: str = Field(default="", description="File content (for type=create)")
    new_path: str = Field(default="", description="New path (for type=rename)")
    dest_path: str = Field(default="", description="Destination path (for type=copy)")
    command: str = Field(default="", description="Shell command (for type=execute)")
    continue_on_error: bool = Field(default=False, description="Continue if this operation fails")

    @field_validator("command")
    @classmethod
    def validate_command(cls, v):
        if v:
            from app.security import sanitize_command

            sanitize_command(v)
        return v


class BatchExecuteRequest(BaseModel):
    """Request to execute batch operations."""

    context_id: str = Field(..., min_length=1)
    operations: list[BatchOperation] = Field(..., min_length=1, max_length=50)
    auto_commit: bool = Field(default=False, description="Auto-commit all changes")
    commit_message: str = Field(default="", description="Commit message")
    run_validation: bool = Field(default=False, description="Run validation after all operations")


class BatchOperationResultResponse(BaseModel):
    """Result of single batch operation."""

    operation: str
    path: str
    success: bool
    output: str = ""
    error: str | None = None
    duration: float = 0.0
    lines_changed: int = 0


class BatchExecuteResponse(BaseModel):
    """Response after batch operations."""

    transaction_id: str
    overall_success: bool
    summary: str
    total_duration: float
    operations: list[BatchOperationResultResponse]
    git_commit: str | None = None
    validation_result: dict | None = None


class BatchReadRequest(BaseModel):
    """Request to read multiple files."""

    session_id: str = Field(..., min_length=1)
    paths: list[str] = Field(..., min_length=1, max_length=20)


class BatchReadResponse(BaseModel):
    """Response with multiple file contents."""

    files: dict[str, str] = Field(default_factory=dict)
    errors: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Code Intelligence
# ---------------------------------------------------------------------------


class CodeSearchRequest(BaseModel):
    """Request to search code."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1, description="Directory to search in")
    query: str = Field(..., min_length=1)
    language: str = Field(default="py", description="File extension without dot")
    context_lines: int = Field(default=3, ge=0, le=10)


class CodeSearchResultItem(BaseModel):
    """Single search result."""

    path: str
    line: int
    column: int
    content: str


class CodeSearchResponse(BaseModel):
    """Response for code search."""

    query: str
    results: list[CodeSearchResultItem]
    count: int


class CodeInsertRequest(BaseModel):
    """Request to insert code intelligently."""

    context_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    instruction: str = Field(..., min_length=1, description="Natural language instruction")
    language: str = Field(default="python")
    auto_commit: bool = Field(default=False)


class CodeInsertSuggestion(BaseModel):
    """Code insertion suggestion."""

    insert_after: str
    code: str
    explanation: str
    line_number: int


class CodeInsertResponse(BaseModel):
    """Response after intelligent insertion."""

    success: bool
    path: str
    suggestion: CodeInsertSuggestion
    applied: bool = False
    git_commit: str | None = None


class CodeGenerateRequest(BaseModel):
    """Request to generate code."""

    instruction: str = Field(..., min_length=1)
    language: str = Field(default="python")


class CodeGenerateResponse(BaseModel):
    """Response with generated code."""

    code: str
    language: str
    explanation: str


class CodeCompleteRequest(BaseModel):
    """Request for code completion."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    partial_code: str = Field(..., min_length=1)
    language: str = Field(default="python")


class CodeCompleteResponse(BaseModel):
    """Response with completion suggestion."""

    completion: str
    context: str


# ---------------------------------------------------------------------------
# Error Recovery
# ---------------------------------------------------------------------------


class CreateBackupRequest(BaseModel):
    """Request to create a backup."""

    context_id: str = Field(..., min_length=1)
    name: str = Field(default="auto_backup", description="Backup name")


class RestoreBackupRequest(BaseModel):
    """Request to restore from backup."""

    context_id: str = Field(..., min_length=1)
    backup_id: str | None = Field(default=None, description="Specific backup ID or latest")


class BackupInfo(BaseModel):
    """Backup information."""

    id: str
    name: str
    created_at: float
    files_changed: list[str] = Field(default_factory=list)


class ListBackupsResponse(BaseModel):
    """Response with list of backups."""

    backups: list[BackupInfo]
    count: int


class RecoveryActionResponse(BaseModel):
    """Response for recovery actions."""

    success: bool
    message: str
    backup_id: str | None = None
    restored_files: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Global Search & Replace
# ---------------------------------------------------------------------------


class GlobalSearchRequest(BaseModel):
    """Request for global search."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    query: str = Field(..., min_length=1)
    file_pattern: str = Field(default="*", description="File glob pattern")
    use_regex: bool = Field(default=False)
    case_sensitive: bool = Field(default=True)
    context_lines: int = Field(default=2, ge=0, le=5)


class SearchMatchItem(BaseModel):
    """Single search match."""

    path: str
    line: int
    column: int
    content: str


class GlobalSearchResponse(BaseModel):
    """Response for global search."""

    query: str
    matches: list[SearchMatchItem]
    total_count: int
    files_affected: list[str]


class GlobalReplaceRequest(BaseModel):
    """Request for global replace."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    search: str = Field(..., min_length=1)
    replace: str = Field(default="")
    file_pattern: str = Field(default="*")
    use_regex: bool = Field(default=False)
    case_sensitive: bool = Field(default=True)
    dry_run: bool = Field(default=False, description="Preview changes without applying")
    auto_commit: bool = Field(default=False)
    context_id: str | None = Field(default=None)


class ReplaceResultItem(BaseModel):
    """Single replace result."""

    path: str
    replacements_count: int
    success: bool
    error: str | None = None


class GlobalReplaceResponse(BaseModel):
    """Response for global replace."""

    search: str
    replace: str
    results: list[ReplaceResultItem]
    total_replacements: int
    files_modified: int
    dry_run: bool
    git_commit: str | None = None


# ---------------------------------------------------------------------------
# File Tree Explorer
# ---------------------------------------------------------------------------


class FileTreeRequest(BaseModel):
    """Request to get file tree."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    depth: int = Field(default=2, ge=1, le=5)
    show_hidden: bool = Field(default=False)
    max_files: int = Field(default=100, ge=10, le=1000)


class FileTreeNode(BaseModel):
    """Node in file tree."""

    name: str
    path: str
    type: str
    size: int = 0
    permissions: str = ""
    modified_at: str = ""
    children: list["FileTreeNode"] = []


class FileTreeResponse(BaseModel):
    """Response with file tree."""

    root: FileTreeNode
    total_files: int
    total_directories: int


# ---------------------------------------------------------------------------
# Template Library
# ---------------------------------------------------------------------------


class TemplateInfo(BaseModel):
    """Template information."""

    id: str
    name: str
    description: str
    language: str


class TemplateListResponse(BaseModel):
    """Response with list of templates."""

    templates: list[TemplateInfo]
    count: int


class TemplateGetRequest(BaseModel):
    """Request to get template."""

    template_id: str = Field(..., min_length=1)


class TemplateRenderRequest(BaseModel):
    """Request to render template."""

    context_id: str = Field(..., min_length=1)
    template_id: str = Field(..., min_length=1)
    params: dict = Field(default_factory=dict)
    target_path: str = Field(..., min_length=1)
    auto_commit: bool = Field(default=False)


class TemplateRenderResponse(BaseModel):
    """Response after rendering template."""

    success: bool
    template_id: str
    target_path: str
    code: str
    git_commit: str | None = None


# ---------------------------------------------------------------------------
# Smart Diff
# ---------------------------------------------------------------------------


class DiffLine(BaseModel):
    """Single diff line."""

    type: str  # equal, added, removed
    old_line: int | None = None
    new_line: int | None = None
    content: str


class DiffResponse(BaseModel):
    """Response with diff information."""

    unified_diff: str
    inline_diff: list[DiffLine]
    changes: dict
    old_path: str
    new_path: str


class FileEditWithContextResponse(BaseModel):
    """Response after editing a file with context."""

    path: str
    operations_applied: int
    changed: bool
    success: bool = True
    git_commit: str | None = None
    validation_result: ValidationReportResponse | None = None
    warning: str | None = None
    diff: DiffResponse | None = None


# ---------------------------------------------------------------------------
# Project Analytics
# ---------------------------------------------------------------------------


class ProjectAnalyticsRequest(BaseModel):
    """Request to analyze project."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


class FileStats(BaseModel):
    """File statistics."""

    total_files: int
    total_directories: int
    extensions: dict[str, int]


class CodeStats(BaseModel):
    """Code statistics."""

    python_lines_of_code: int
    classes: int
    functions: int


class GitStats(BaseModel):
    """Git statistics."""

    is_git_repo: bool
    total_commits: int = 0
    branches: int = 0
    contributors: int = 0
    last_commit: str = ""


class TestStats(BaseModel):
    """Test statistics."""

    test_files: int
    total_tests: int
    has_tests: bool


class DependencyStats(BaseModel):
    """Dependency statistics."""

    requirements_count: int
    has_pyproject: bool
    outdated_packages: int


class ProjectAnalyticsResponse(BaseModel):
    """Response with project analytics."""

    project_path: str
    files: FileStats
    code: CodeStats
    git: GitStats
    tests: TestStats
    dependencies: DependencyStats


# ---------------------------------------------------------------------------
# Server Management
# ---------------------------------------------------------------------------


class ServerInfo(BaseModel):
    """Server information."""

    id: str
    name: str
    host: str
    port: int
    username: str
    description: str
    tags: list[str]
    status: str
    last_check: float | None = None
    has_session: bool = False


class ServerListResponse(BaseModel):
    """Response with server list."""

    servers: list[ServerInfo]
    count: int


class AddServerRequest(BaseModel):
    """Request to add server."""

    id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    host: str = Field(..., min_length=1)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(default="root")
    description: str = Field(default="")
    tags: list[str] = Field(default_factory=list)


class ConnectServerRequest(BaseModel):
    """Request to connect to server."""

    password: SecretStr | None = Field(
        default=None,
        description="SSH password. Hidden from repr/model dumps.",
    )
    private_key: SecretStr | None = Field(
        default=None,
        description="Private SSH key content. Hidden from repr/model dumps.",
    )


class ServerConnectResponse(BaseModel):
    """Response after connecting to server."""

    server_id: str
    session_id: str
    status: str
    message: str


# ---------------------------------------------------------------------------
# PTY (interactive Terminal)
# ---------------------------------------------------------------------------


class PTYCreateRequest(BaseModel):
    """Request to create PTY session."""

    term: str = Field(default="xterm-256color")
    rows: int = Field(default=24, ge=1)
    cols: int = Field(default=80, ge=1)


class PTYInputRequest(BaseModel):
    """Request to send input to PTY."""

    data: str = Field(..., min_length=1)


class PTYOutputResponse(BaseModel):
    """Response with PTY output."""

    output: str
    eof: bool = False


class PTYCloseRequest(BaseModel):
    """Request to close PTY."""

    session_id: str = Field(..., min_length=1)


# ---------------------------------------------------------------------------
# Snapshot System
# ---------------------------------------------------------------------------


class SnapshotInfo(BaseModel):
    """Snapshot information."""

    id: str
    name: str
    context_id: str
    created_at: float
    files: list[str]
    description: str
    git_commit_before: str | None = None
    size_bytes: int = 0


class CreateSnapshotRequest(BaseModel):
    """Request to create snapshot."""

    context_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = Field(default="")


class RestoreSnapshotRequest(BaseModel):
    """Request to restore snapshot."""

    context_id: str = Field(..., min_length=1)
    snapshot_id: str = Field(..., min_length=1)


class SnapshotListResponse(BaseModel):
    """Response with snapshot list."""

    snapshots: list[SnapshotInfo]
    count: int


class SnapshotActionResponse(BaseModel):
    """Response for snapshot actions."""

    success: bool
    message: str
    snapshot_id: str | None = None
    restored_files: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# CI/CD Webhooks
# ---------------------------------------------------------------------------


class WebhookConfigResponse(BaseModel):
    """Webhook configuration."""

    id: str
    name: str
    webhook_type: str
    target_path: str
    deploy_command: str
    context_id: str
    notify_url: str | None = None
    enabled: bool


class WebhookListResponse(BaseModel):
    """Response with webhook list."""

    webhooks: list[WebhookConfigResponse]
    count: int


class CreateWebhookRequest(BaseModel):
    """Request to create webhook."""

    name: str = Field(..., min_length=1)
    webhook_type: str = Field(default="generic")
    target_path: str = Field(..., min_length=1)
    deploy_command: str = Field(..., min_length=1)
    context_id: str = Field(..., min_length=1)
    notify_url: str | None = Field(default=None)


class DeployRequest(BaseModel):
    """Request to trigger deployment."""

    session_id: str = Field(..., min_length=1)


class DeployResponse(BaseModel):
    """Response after deployment trigger."""

    status: str
    job_id: str | None = None
    message: str


class DeploymentInfo(BaseModel):
    """Deployment information."""

    id: str
    webhook_id: str
    webhook_name: str
    status: str
    timestamp: float


# ---------------------------------------------------------------------------
# Project Introspection
# ---------------------------------------------------------------------------


class ProjectStructureRequest(BaseModel):
    """Request to get project structure."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    include_git_status: bool = Field(default=True)
    max_depth: int = Field(default=3, ge=1, le=10)


class FileMetadata(BaseModel):
    """File metadata for introspection."""

    name: str
    path: str
    type: str = Field(..., pattern="^(file|directory|symlink)$")
    size: int = 0
    permissions: str = ""
    modified_at: str | None = None
    git_status: str | None = None
    extension: str | None = None


class ProjectStructureResponse(BaseModel):
    """Response with project structure."""

    path: str
    total_files: int
    total_directories: int
    files: list[FileMetadata]
    tree: dict = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Batch Edit
# ---------------------------------------------------------------------------


class BatchEditOperation(BaseModel):
    """Single file edit operation for batch editing."""

    path: str = Field(..., min_length=1)
    operations: list[EditOperation] = Field(..., min_length=1)


class BatchEditRequest(BaseModel):
    """Request for batch file editing."""

    session_id: str = Field(..., min_length=1)
    files: list[BatchEditOperation] = Field(..., min_length=1)
    commit_message: str | None = Field(default=None)


class BatchEditResult(BaseModel):
    """Result of editing a single file in batch."""

    path: str
    success: bool
    operations_applied: int
    changed: bool
    error: str | None = None


class BatchEditResponse(BaseModel):
    """Response after batch editing."""

    results: list[BatchEditResult]
    total_files: int
    files_changed: int
    total_operations: int
    git_commit: str | None = None


class BulkExecuteRequest(BaseModel):
    """Request for bulk command execution."""

    session_id: str = Field(..., min_length=1)
    commands: list[str] = Field(..., min_length=1, max_length=100)


class BulkExecuteResult(BaseModel):
    """Result of single bulk command."""

    command: str
    success: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int = -1
    duration: float = 0.0
    error: str | None = None


class BulkExecuteResponse(BaseModel):
    """Response after bulk command execution."""

    results: list[BulkExecuteResult]
    total_commands: int
    successful: int
    failed: int
    total_duration: float


# ---------------------------------------------------------------------------
# Upload/download (JSON Body Fallback)
# ---------------------------------------------------------------------------


class FileUploadRequest(BaseModel):
    """Request to upload file via JSON body."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    content: str = Field(
        ..., min_length=1, max_length=10_000_000, description="Base64-encoded content"
    )


class FileUploadResponse(BaseModel):
    """Response after file upload."""

    success: bool = True
    path: str
    size: int
    method: str = "json"


class FileDownloadRequest(BaseModel):
    """Request to download file via JSON body."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


class FileWriteRequest(BaseModel):
    """Request to write file via JSON body (atomic, no heredoc)."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    content: str = Field(..., description="Raw file content (not base64)")
    mode: str = Field(default="write", pattern="^(write|append)$")


class FileWriteResponse(BaseModel):
    """Response after writing file."""

    success: bool = True
    path: str
    size: int
    mode: str


# ---------------------------------------------------------------------------
# AST Refactor
# ---------------------------------------------------------------------------


class ASTRefactorRenameRequest(BaseModel):
    """Request to rename a symbol using AST.

    Either 'path' (single file) or 'files' (multiple files) must be provided.
    """

    session_id: str = Field(..., min_length=1)
    path: str | None = Field(default=None, min_length=1, description="Single file path")
    files: list[str] = Field(
        default_factory=list, description="Multiple file paths (alternative to 'path')"
    )
    old_name: str = Field(..., min_length=1)
    new_name: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def check_path_or_files(self):
        if not self.path and not self.files:
            raise ValueError("Either 'path' or 'files' must be provided")
        return self


class ASTRefactorFileResult(BaseModel):
    """Result of renaming in a single file."""

    path: str
    success: bool
    replacements: int
    error: str | None = None


class ASTRefactorRenameResponse(BaseModel):
    """Response after AST rename operation."""

    success: bool = True
    path: str = ""  # backward compat for single file
    old_name: str
    new_name: str
    replacements: int = 0
    code: str = ""
    files: list[ASTRefactorFileResult] = Field(
        default_factory=list, description="Results per file when 'files' array used"
    )
    total_files: int = 0
    files_changed: int = 0


class ASTRefactorExtractRequest(BaseModel):
    """Request to extract code block into function."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    start_line: int = Field(..., ge=1)
    end_line: int = Field(..., ge=1)
    func_name: str = Field(..., min_length=1, pattern="^[a-zA-Z_][a-zA-Z0-9_]*$")


class ASTRefactorExtractResponse(BaseModel):
    """Response after extract function operation."""

    success: bool = True
    path: str
    func_name: str
    code: str


class ASTAnalyzeRequest(BaseModel):
    """Request to analyze code structure."""

    session_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


class ASTAnalyzeResponse(BaseModel):
    """Response with code structure analysis."""

    path: str
    functions: list[dict]
    classes: list[dict]
    imports: list[str]
    variables: list[dict]


# ---------------------------------------------------------------------------
# Known Hosts
# ---------------------------------------------------------------------------


class KnownHostEntry(BaseModel):
    """Host key entry from the known-hosts store."""

    host: str
    port: int
    key_type: str
    fingerprint: str


class KnownHostCheckResponse(BaseModel):
    """Preflight trust check response."""

    status: str
    host: str
    port: int


class KnownHostAddRequest(BaseModel):
    """Add a host key to known-hosts."""

    host: str = Field(..., min_length=1)
    port: int = Field(22, ge=1, le=65535)


class KnownHostLookupResponse(BaseModel):
    """Single host entry lookup."""

    host: str
    port: int
    key_type: str
    fingerprint: str
