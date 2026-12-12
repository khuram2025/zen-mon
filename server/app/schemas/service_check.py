import re
from datetime import datetime
from typing import Literal, Optional
from urllib.parse import urlsplit
from uuid import UUID
from pydantic import BaseModel, Field, field_validator, model_validator


Criticality = Literal["critical", "high", "medium", "low"]


def _blank_to_none(value: Optional[str]) -> Optional[str]:
    return (value or "").strip() or None


def _validate_runbook_url(value: Optional[str]) -> Optional[str]:
    """Runbook links must be absolute http(s) URLs (no javascript:/data: links)."""
    value = _blank_to_none(value)
    if value is None:
        return None
    if len(value) > 2048:
        raise ValueError("Runbook URL must be at most 2048 characters")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Runbook URL must be an absolute http:// or https:// URL")
    return value


_STATUS_PATTERN_RE = re.compile(r"^\s*([1-5][0-9xX]{2}|[1-5][0-9]{2}-[1-5][0-9]{2})\s*$")


def _validate_statuses(value: Optional[str]) -> Optional[str]:
    """Validate a comma-separated list of status patterns.

    Each item may be an exact code (200), a wildcard (2xx, 4xx) or
    a range (200-299). Returns the cleaned, comma-joined string.
    """
    if value is None:
        return None
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        return None
    cleaned: list[str] = []
    for p in parts:
        if not _STATUS_PATTERN_RE.match(p):
            raise ValueError(
                f"Invalid status pattern: '{p}'. "
                "Use exact codes (200), wildcards (2xx) or ranges (200-299)."
            )
        cleaned.append(p.lower())
    return ",".join(cleaned)


class ServiceWorkflowStep(BaseModel):
    """One browser-like request in an authenticated service journey."""

    name: str = Field(..., min_length=1, max_length=120)
    url: str = Field(..., max_length=2048)
    method: str = Field(default="GET", pattern="^(GET|POST|HEAD|PUT)$")
    headers: dict[str, str] = Field(default_factory=dict)
    body: Optional[str] = Field(default=None, max_length=32768)
    expected_statuses: str = Field(default="200", max_length=255)
    content_match: Optional[str] = Field(default=None, max_length=1024)
    follow_redirects: bool = True

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Workflow step URL must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password:
            raise ValueError("Credentials must not be embedded in a workflow URL")
        return value

    @field_validator("expected_statuses")
    @classmethod
    def _check_expected_statuses(cls, value: str) -> str:
        return _validate_statuses(value) or "200"

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 30:
            raise ValueError("A workflow step may have at most 30 headers")
        for key, header_value in value.items():
            if not key.strip() or "\n" in key or "\r" in key:
                raise ValueError("Invalid HTTP header name")
            if "\n" in header_value or "\r" in header_value:
                raise ValueError("HTTP header values cannot contain line breaks")
        return value


def _validate_workflow_origin(target_url: str | None, steps: list[ServiceWorkflowStep], credential_id: UUID | None) -> None:
    if not steps:
        return
    def origin(value: str):
        parsed = urlsplit(value)
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        return parsed.scheme.lower(), parsed.hostname, port

    base_origin = origin(target_url or steps[0].url)
    for step in steps:
        if origin(step.url) != base_origin:
            raise ValueError("All workflow steps must use the same origin")
    # Transport security depends on the selected credential type, which cannot
    # be resolved from a UUID inside a Pydantic model.  The service layer
    # validates it after loading the encrypted credential metadata.


class ServiceCredentialCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    auth_type: str = Field(..., pattern="^(basic|bearer|form|ntlm)$")
    username: Optional[str] = Field(default=None, max_length=255)
    secret: str = Field(..., min_length=1, max_length=8192)
    description: Optional[str] = Field(default=None, max_length=1024)

    @model_validator(mode="after")
    def _username_required(self):
        if self.auth_type in {"basic", "form", "ntlm"} and not (self.username or "").strip():
            raise ValueError("Username is required for Basic, form, and Windows Integrated authentication")
        return self


class ServiceCredentialUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    auth_type: Optional[str] = Field(default=None, pattern="^(basic|bearer|form|ntlm)$")
    username: Optional[str] = Field(default=None, max_length=255)
    secret: Optional[str] = Field(default=None, min_length=1, max_length=8192)
    description: Optional[str] = Field(default=None, max_length=1024)


class ServiceCredentialResponse(BaseModel):
    id: UUID
    name: str
    auth_type: str
    username: Optional[str] = None
    description: Optional[str] = None
    has_secret: bool = True
    used_by: int = 0
    created_at: datetime
    updated_at: Optional[datetime] = None


class NetworkConfigMixin(BaseModel):
    @field_validator("config", check_fields=False)
    @classmethod
    def validate_ip_version(cls, value):
        if value is not None and value.get("ip_version", "auto") not in ("auto", "ipv4", "ipv6"):
            raise ValueError("IP version must be auto, ipv4 or ipv6")
        return value


class ServiceCheckCreate(NetworkConfigMixin):
    device_id: Optional[UUID] = None
    # The server the check runs on (combined rules, migrate-212); optional.
    server_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    parent_check_id: Optional[UUID] = None
    name: str = Field(..., max_length=255)
    check_type: str = Field(..., pattern="^(http|tcp|tls|icmp|dns)$")
    level: int = Field(default=1, ge=1, le=3)
    config: dict = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    retry_count: int = Field(default=3, ge=1, le=10)
    retry_delay_s: int = Field(default=10, ge=1, le=600)
    down_check_interval: int = Field(default=30, ge=10, le=3600)
    credential_id: Optional[UUID] = None
    workflow_operator: str = Field(default="all", pattern="^(all|any)$")
    workflow_steps: list[ServiceWorkflowStep] = Field(default_factory=list, max_length=10)
    enabled: bool = True
    target_host: str = Field(..., max_length=255)
    target_port: Optional[int] = Field(default=None, ge=1, le=65535)
    target_url: Optional[str] = Field(default=None, max_length=2048)
    http_method: str = Field(default="GET", pattern="^(GET|POST|HEAD|PUT)$")
    http_headers: dict = Field(default_factory=dict)
    http_body: Optional[str] = None
    http_expected_status: int = Field(default=200, ge=100, le=599)
    http_expected_statuses: Optional[str] = Field(default=None, max_length=255)
    http_content_match: Optional[str] = None
    http_follow_redirects: bool = True
    http_ignore_tls_errors: bool = False
    http_allow_insecure_auth: bool = False
    tls_warn_days: int = Field(default=30, ge=1, le=365)
    tls_critical_days: int = Field(default=7, ge=1, le=365)
    check_interval: int = Field(default=60, ge=10, le=3600)
    timeout: int = Field(default=10, ge=1, le=60)
    description: Optional[str] = None
    sla_target_pct: Optional[float] = Field(default=None, gt=0, le=100)
    criticality: Optional[Criticality] = None
    business_owner: Optional[str] = Field(default=None, max_length=255)
    owner_team: Optional[str] = Field(default=None, max_length=255)
    runbook_url: Optional[str] = None

    @field_validator("http_expected_statuses")
    @classmethod
    def _check_statuses(cls, v):
        return _validate_statuses(v)

    @field_validator("business_owner", "owner_team")
    @classmethod
    def _blank_owner(cls, v):
        return _blank_to_none(v)

    @field_validator("runbook_url")
    @classmethod
    def _check_runbook(cls, v):
        return _validate_runbook_url(v)

    @model_validator(mode="after")
    def _check_workflow(self):
        if self.workflow_steps and self.check_type != "http":
            raise ValueError("Multi-step workflows are supported only for HTTP checks")
        _validate_workflow_origin(self.target_url, self.workflow_steps, self.credential_id)
        return self


class ServiceCheckUpdate(NetworkConfigMixin):
    # Accepted only so a changed type can be rejected explicitly (422) rather
    # than silently ignored; the type of an existing monitor is immutable.
    check_type: Optional[str] = None
    name: Optional[str] = Field(default=None, max_length=255)
    server_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    parent_check_id: Optional[UUID] = None
    level: Optional[int] = Field(default=None, ge=1, le=3)
    config: Optional[dict] = None
    tags: Optional[list[str]] = None
    retry_count: Optional[int] = Field(default=None, ge=1, le=10)
    retry_delay_s: Optional[int] = Field(default=None, ge=1, le=600)
    down_check_interval: Optional[int] = Field(default=None, ge=10, le=3600)
    credential_id: Optional[UUID] = None
    workflow_operator: Optional[str] = Field(default=None, pattern="^(all|any)$")
    workflow_steps: Optional[list[ServiceWorkflowStep]] = Field(default=None, max_length=10)
    enabled: Optional[bool] = None
    target_host: Optional[str] = Field(default=None, max_length=255)
    target_port: Optional[int] = Field(default=None, ge=1, le=65535)
    target_url: Optional[str] = Field(default=None, max_length=2048)
    http_method: Optional[str] = Field(default=None, pattern="^(GET|POST|HEAD|PUT)$")
    http_headers: Optional[dict] = None
    http_body: Optional[str] = None
    http_expected_status: Optional[int] = Field(default=None, ge=100, le=599)
    http_expected_statuses: Optional[str] = Field(default=None, max_length=255)
    http_content_match: Optional[str] = None
    http_follow_redirects: Optional[bool] = None
    http_ignore_tls_errors: Optional[bool] = None
    http_allow_insecure_auth: Optional[bool] = None
    tls_warn_days: Optional[int] = Field(default=None, ge=1, le=365)
    tls_critical_days: Optional[int] = Field(default=None, ge=1, le=365)
    check_interval: Optional[int] = Field(default=None, ge=10, le=3600)
    timeout: Optional[int] = Field(default=None, ge=1, le=60)
    description: Optional[str] = None
    # Explicit null clears the objective back to the policy default.
    sla_target_pct: Optional[float] = Field(default=None, gt=0, le=100)
    criticality: Optional[Criticality] = None
    business_owner: Optional[str] = Field(default=None, max_length=255)
    owner_team: Optional[str] = Field(default=None, max_length=255)
    runbook_url: Optional[str] = None

    @field_validator("http_expected_statuses")
    @classmethod
    def _check_statuses(cls, v):
        return _validate_statuses(v)

    @field_validator("business_owner", "owner_team")
    @classmethod
    def _blank_owner(cls, v):
        return _blank_to_none(v)

    @field_validator("runbook_url")
    @classmethod
    def _check_runbook(cls, v):
        return _validate_runbook_url(v)


class ServiceCheckResponse(BaseModel):
    id: UUID
    device_id: Optional[UUID] = None
    server_id: Optional[UUID] = None
    device_hostname: Optional[str] = None
    group_id: Optional[UUID] = None
    group_name: Optional[str] = None
    parent_check_id: Optional[UUID] = None
    parent_check_name: Optional[str] = None
    name: str
    check_type: str
    level: int = 1
    config: dict = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    retry_count: int = 3
    retry_delay_s: int = 10
    down_check_interval: int = 30
    verification_attempt: int = 0
    credential_id: Optional[UUID] = None
    credential_name: Optional[str] = None
    credential_auth_type: Optional[str] = None
    workflow_operator: str = "all"
    workflow_steps: list[ServiceWorkflowStep] = Field(default_factory=list)
    in_maintenance: bool = False
    enabled: bool
    target_host: str
    target_port: Optional[int] = None
    target_url: Optional[str] = None
    http_method: str
    http_expected_status: int
    http_expected_statuses: Optional[str] = None
    http_content_match: Optional[str] = None
    http_follow_redirects: bool
    http_ignore_tls_errors: bool = False
    http_allow_insecure_auth: bool = False
    tls_warn_days: int
    tls_critical_days: int
    check_interval: int
    timeout: int
    status: str
    last_check_at: Optional[datetime] = None
    last_response_ms: Optional[float] = None
    last_error: Optional[str] = None
    tls_expiry_date: Optional[datetime] = None
    tls_days_remaining: Optional[int] = None
    tls_issuer: Optional[str] = None
    tls_subject: Optional[str] = None
    description: Optional[str] = None
    sla_target_pct: Optional[float] = None
    criticality: Optional[str] = None
    business_owner: Optional[str] = None
    owner_team: Optional[str] = None
    runbook_url: Optional[str] = None
    # Evidence freshness against the appliance clock: enabled checks whose last
    # result is older than 3x the effective interval + timeout + 60 s.
    stale: bool = False
    evidence_age_sec: Optional[float] = None
    # When an enabled check entered its current down/warning state (list only).
    status_since: Optional[datetime] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class ServiceFleetSlowest(BaseModel):
    id: UUID
    name: str
    response_ms: float


class ServiceIntervalCount(BaseModel):
    interval_sec: int
    count: int


class ServiceCheckSummary(BaseModel):
    total: int
    # Enabled monitors; up/down/warning/degraded/unknown count only these.
    active: Optional[int] = None
    up: int
    down: int
    warning: int
    degraded: int
    unknown: int
    paused: int = 0
    stale: int = 0
    in_maintenance: int = 0
    server_time: Optional[datetime] = None
    # Fleet response time from each probing monitor's latest successful result (not stale,
    # not Down). None when no monitor has a current reading; never 0 for "no data".
    response_median_ms: Optional[float] = None
    response_sample_count: int = 0
    response_slowest: list[ServiceFleetSlowest] = []
    # Normal probe interval of enabled monitors, most common first.
    check_intervals: list[ServiceIntervalCount] = []


class ServiceMetricPoint(BaseModel):
    network_diagnostics: Optional[dict] = None
    timestamp: datetime
    response_ms: Optional[float] = None
    is_up: Optional[bool] = None
    status_code: Optional[int] = None
    tls_days_remaining: Optional[int] = None
    error_message: Optional[str] = None
    # Bucketed points only (null for raw probes): exact per-bucket evidence.
    uptime_pct: Optional[float] = None
    sample_count: Optional[int] = None
    failed_count: Optional[int] = None
    p95_response_ms: Optional[float] = None
    max_response_ms: Optional[float] = None
    # latest-probes only: True for an on-demand "Test now" probe (poller_id api-test).
    manual: Optional[bool] = None
    # latest-probes only: where the probe ran: "central" (the controller), a sensor's
    # poller id (matches monitoring-sites `poller_id`), or "api-test" for a manual probe.
    source: Optional[str] = None


class ServiceMetricResponse(BaseModel):
    service_check_id: UUID
    granularity: str
    from_time: datetime
    to_time: datetime
    points: list[ServiceMetricPoint]
    bucket_sec: Optional[int] = None
    truncated: bool = False
    total_samples: int = 0
    percentile_basis: str = "per_probe"


class ServiceCheckGroupCreate(BaseModel):
    name: str = Field(..., max_length=120)
    description: Optional[str] = None
    color: Optional[str] = Field(default=None, max_length=20)


class ServiceCheckGroupUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    description: Optional[str] = None
    color: Optional[str] = Field(default=None, max_length=20)


class ServiceCheckGroupResponse(BaseModel):
    id: UUID
    name: str
    description: Optional[str] = None
    color: Optional[str] = None
    check_count: int = 0
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class ServiceMaintenanceCreate(BaseModel):
    scope_type: str = Field(..., pattern="^(check|group|tag|all)$")
    scope_check_id: Optional[UUID] = None
    scope_group_id: Optional[UUID] = None
    scope_tag: Optional[str] = Field(default=None, max_length=120)
    # starts_at omitted -> appliance "now". Either ends_at or duration_minutes.
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    duration_minutes: Optional[int] = Field(default=None, ge=1, le=10080)
    reason: Optional[str] = Field(default=None, max_length=2000)


class ServiceMaintenanceEnd(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=2000)


class ServiceMaintenancePatch(BaseModel):
    ends_at: Optional[datetime] = None
    reason: Optional[str] = Field(default=None, max_length=2000)


class ServiceCheckNoteCreate(BaseModel):
    body: str = Field(..., min_length=1, max_length=4000)
    incident_started_at: Optional[datetime] = None
    assignee: Optional[str] = Field(default=None, max_length=255)

    @field_validator("body")
    @classmethod
    def _body_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Note body must not be blank")
        return v

    @field_validator("assignee")
    @classmethod
    def _blank_assignee(cls, v):
        return _blank_to_none(v)


class ServiceCheckTemplateCreate(BaseModel):
    name: str = Field(..., max_length=120)
    description: Optional[str] = None
    check_type: str = Field(..., pattern="^(http|tcp|tls|icmp|dns)$")
    level: int = Field(default=1, ge=1, le=3)
    config: dict = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    default_interval: int = Field(default=60, ge=10, le=3600)
    default_timeout: int = Field(default=10, ge=1, le=60)
    default_retry_count: int = Field(default=3, ge=1, le=10)
    default_retry_delay_s: int = Field(default=10, ge=1, le=600)
    target_url_template: Optional[str] = Field(default=None, max_length=2048)
    target_port_default: Optional[int] = Field(default=None, ge=1, le=65535)
    http_method: Optional[str] = Field(default=None, pattern="^(GET|POST|HEAD|PUT)$")
    http_expected_status: Optional[int] = Field(default=None, ge=100, le=599)
    http_expected_statuses: Optional[str] = Field(default=None, max_length=255)
    http_content_match: Optional[str] = None
    http_follow_redirects: Optional[bool] = None
    tls_warn_days: Optional[int] = Field(default=None, ge=1, le=365)
    tls_critical_days: Optional[int] = Field(default=None, ge=1, le=365)

    @field_validator("http_expected_statuses")
    @classmethod
    def _check_statuses(cls, v):
        return _validate_statuses(v)


class ServiceCheckTemplateUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    description: Optional[str] = None
    level: Optional[int] = Field(default=None, ge=1, le=3)
    config: Optional[dict] = None
    tags: Optional[list[str]] = None
    default_interval: Optional[int] = Field(default=None, ge=10, le=3600)
    default_timeout: Optional[int] = Field(default=None, ge=1, le=60)
    default_retry_count: Optional[int] = Field(default=None, ge=1, le=10)
    default_retry_delay_s: Optional[int] = Field(default=None, ge=1, le=600)
    target_url_template: Optional[str] = Field(default=None, max_length=2048)
    target_port_default: Optional[int] = Field(default=None, ge=1, le=65535)
    http_method: Optional[str] = Field(default=None, pattern="^(GET|POST|HEAD|PUT)$")
    http_expected_status: Optional[int] = Field(default=None, ge=100, le=599)
    http_expected_statuses: Optional[str] = Field(default=None, max_length=255)
    http_content_match: Optional[str] = None
    http_follow_redirects: Optional[bool] = None
    tls_warn_days: Optional[int] = Field(default=None, ge=1, le=365)
    tls_critical_days: Optional[int] = Field(default=None, ge=1, le=365)

    @field_validator("http_expected_statuses")
    @classmethod
    def _check_statuses(cls, v):
        return _validate_statuses(v)


class ServiceCheckTemplateResponse(BaseModel):
    id: UUID
    name: str
    description: Optional[str] = None
    check_type: str
    level: int
    config: dict = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    default_interval: int
    default_timeout: int
    default_retry_count: int
    default_retry_delay_s: int
    target_url_template: Optional[str] = None
    target_port_default: Optional[int] = None
    http_method: Optional[str] = None
    http_expected_status: Optional[int] = None
    http_expected_statuses: Optional[str] = None
    http_content_match: Optional[str] = None
    http_follow_redirects: Optional[bool] = None
    tls_warn_days: Optional[int] = None
    tls_critical_days: Optional[int] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class ServiceCheckTemplateApply(BaseModel):
    device_ids: list[UUID] = Field(default_factory=list)
    group_id: Optional[UUID] = None
    name_prefix: Optional[str] = Field(default=None, max_length=200)
    enabled: bool = True


class ServiceCheckTemplateApplyResult(BaseModel):
    created_ids: list[UUID]
    skipped: list[dict]  # [{device_id, reason}]


class ServiceMaintenanceResponse(BaseModel):
    id: UUID
    scope_type: str
    scope_check_id: Optional[UUID] = None
    scope_group_id: Optional[UUID] = None
    scope_tag: Optional[str] = None
    scope_label: Optional[str] = None  # human label for UI ("All monitors", group name, etc.)
    starts_at: datetime
    ends_at: datetime
    reason: Optional[str] = None
    active: bool = False
    created_at: datetime
    created_by_name: Optional[str] = None
    ended_at: Optional[datetime] = None
    ended_by_name: Optional[str] = None
    end_reason: Optional[str] = None
    cancelled_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    # LEAST(ends_at, ended_at) — the end SLA exclusion actually uses.
    effective_ends_at: Optional[datetime] = None
    state: str = "scheduled"  # scheduled|active|ended|cancelled|expired

    model_config = {"from_attributes": True}
