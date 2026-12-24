"""Pydantic data models for Agent Usage Hub ingestion and API contracts."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


class AgentUpsert(BaseModel):
    agent_id: str
    display_name: str
    platform: str
    host_id: str = "local"
    status: Literal["running", "idle", "offline"] = "idle"
    last_seen_at: str | None = None


class TaskUpsert(BaseModel):
    task_id: str
    agent_id: str
    sub_agent_id: str | None = None
    sub_agent_name: str | None = None
    trigger_source: Literal["user", "automation", "subagent", "system"] = "user"
    parent_task_id: str | None = None
    title: str = ""
    status: Literal["running", "idle", "completed", "error"] = "idle"
    active_model: str | None = None
    workspace_path: str | None = None
    project_name: str | None = None
    compaction_count: int = 0
    started_at: str | None = None
    last_active_at: str | None = None
    ended_at: str | None = None


class UsageEventIn(BaseModel):
    event_id: str
    agent_id: str
    sub_agent_id: str | None = None
    sub_agent_name: str | None = None
    task_id: str
    account_id: str | None = None
    provider: str = "unknown"
    model_raw: str = "unknown"
    model_canonical: str | None = None
    call_category: Literal["conversation", "subagent", "compaction", "automation", "auxiliary"] = "conversation"
    thinking_effort: str | None = None
    turn_index: int | None = None
    input_uncached: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output_total: int = 0
    reasoning_tokens: int = 0
    total_tokens: int | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    duration_ms: int | None = None
    duration_quality: Literal["exact", "estimated", "unavailable"] = "unavailable"
    ttft_ms: int | None = None
    decode_tps: float | None = None
    status: Literal["ok", "error", "aborted"] = "ok"
    stop_reason: str | None = None
    error_message: str | None = None
    tool_calls_count: int = 0
    tool_names: list[str] = Field(default_factory=list)
    cost_usd: float | None = None
    cost_is_reported: bool = False
    pricing_model_id: str | None = None
    pricing_version: str | None = None
    cache_savings_usd: float | None = None
    pricing_tier: str | None = None
    occurred_at: str


class QuotaSnapshotIn(BaseModel):
    account_id: str
    window_name: str  # 5h_rolling / 7d_weekly / monthly / cash_balance / budget_monthly
    used_value: float = 0.0
    limit_value: float | None = None
    remaining_value: float | None = None
    unit: str = "percent"  # percent / cny / usd / credits / tokens
    burn_rate_per_hour: float | None = None
    estimated_depletion_at: str | None = None
    resets_at: str | None = None
    source_kind: Literal["exact_api", "embedded_log", "cli_calibrated", "local_estimate", "budget_estimate"] = "local_estimate"
    observed_at: str
    evidence_state: Literal["stable", "suspect", "pending_reset", "contradicted", "unstable", "unknown"] = "stable"
    evidence_reason: str | None = None
    received_at: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class CollectorHeartbeatIn(BaseModel):
    adapter_id: str
    status: Literal["ok", "degraded", "error"] = "ok"
    last_sync_at: str
    events_ingested: int = 0
    error_message: str | None = None


class IngestBatchRequest(BaseModel):
    agents: list[AgentUpsert] = Field(default_factory=list)
    tasks: list[TaskUpsert] = Field(default_factory=list)
    events: list[UsageEventIn] = Field(default_factory=list)
    quotas: list[QuotaSnapshotIn] = Field(default_factory=list)
    heartbeats: list[CollectorHeartbeatIn] = Field(default_factory=list)
    cursors: dict[str, str] = Field(default_factory=dict)


class ExternalQuotaSnapshotIn(BaseModel):
    """Restricted quota model for external HTTP /ingest/batch (forbids spoofing exact_api / embedded_log)."""
    account_id: str
    window_name: str
    used_value: float = 0.0
    limit_value: float | None = None
    remaining_value: float | None = None
    unit: str = "percent"
    burn_rate_per_hour: float | None = None
    estimated_depletion_at: str | None = None
    resets_at: str | None = None
    source_kind: Literal["cli_calibrated", "local_estimate", "budget_estimate"] = "local_estimate"
    observed_at: str
    extra: dict[str, Any] = Field(default_factory=dict)


class ExternalIngestBatchRequest(BaseModel):
    """Restricted external HTTP ingest payload (P0-3: forbids writing internal cursors or spoofing official quotas)."""
    agents: list[AgentUpsert] = Field(default_factory=list)
    tasks: list[TaskUpsert] = Field(default_factory=list)
    events: list[UsageEventIn] = Field(default_factory=list)
    quotas: list[ExternalQuotaSnapshotIn] = Field(default_factory=list)
    heartbeats: list[CollectorHeartbeatIn] = Field(default_factory=list)


class QuotaCalibrationRequest(BaseModel):
    account_id: str
    window_name: str = "5h_rolling"
    used_percent: float | None = None
    remaining_percent: float | None = None
    resets_at: str | None = None
    raw_usage_text: str | None = None


class PricingUpdateRequest(BaseModel):
    exchange_rate_cny_per_usd: float | None = None
    models: dict[str, dict[str, Any]]
    dry_run: bool = False
    recompute_history: bool = True
    only_changed: bool = False
    start_utc: str | None = None
    end_utc: str | None = None


class PricingRecomputeRequest(BaseModel):
    dry_run: bool = True
    only_changed: bool = True
    start_utc: str | None = None
    end_utc: str | None = None
    models: list[str] | None = None
    accounts: list[str] | None = None


class PricingScanRequest(BaseModel):
    vendors: list[str] | None = None
    lookahead_days: int = 45
    timeout_seconds: int = 15
    save_report: bool = True


class SubscriptionPlanUpdateItem(BaseModel):
    account_id: str
    monthly_fee: float = 0.0
    total_net: float | None = None
    fee_currency: Literal["USD", "CNY", "AUD"] = "USD"
    fee_configured: bool = True
    active_from: str | None = None
    active_to: str | None = None
    subscription_status: str | None = None
    billing_note: str | None = None


class SubscriptionPlansUpdateRequest(BaseModel):
    plans: list[SubscriptionPlanUpdateItem]


class TaskTimeWindow(BaseModel):
    start_at: str | None = None
    end_at: str | None = None


class TaskBundleCreateRequest(BaseModel):
    name: str
    description: str = ""
    task_ids: list[str] = Field(default_factory=list)
    exclude_task_ids: list[str] = Field(default_factory=list)
    task_time_windows: dict[str, TaskTimeWindow] = Field(default_factory=dict)
    keyword_query: str = ""


class TaskBundleUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    task_ids: list[str] | None = None
    exclude_task_ids: list[str] | None = None
    task_time_windows: dict[str, TaskTimeWindow] | None = None
    keyword_query: str | None = None


class TaskBundleAnalyzeRequest(BaseModel):
    bundle_id: str | None = None
    name: str | None = None
    task_ids: list[str] = Field(default_factory=list)
    exclude_task_ids: list[str] | None = None
    task_time_windows: dict[str, TaskTimeWindow] | None = None
    keyword_query: str = ""
    start_date: str | None = "all"
    end_date: str | None = "all"
    include_children: bool = True
    include_historical_backfill: bool = False


class CodexBackfillRequest(BaseModel):
    apply: bool = False


class AuthLoginRequest(BaseModel):
    token: str = ""
