export type ConfidenceTier = 'official' | 'cli_calibrated' | 'local_estimate' | 'unknown';
export type EvidenceState = 'stable' | 'suspect' | 'pending_reset' | 'contradicted' | 'unstable' | 'unknown';

export interface CostProvenance {
  estimate_status: 'source_reported' | 'rate_card' | 'mixed_with_fallback' | 'fallback_only' | string;
  source_reported_usd: number;
  rate_card_usd: number;
  fallback_usd: number;
  fallback_tokens: number;
  fallback_share_pct: number;
  billing_identity?: string;
  pricing_model_id?: string | null;
}

export interface QuotaWindow {
  window_name: string;
  used_value: number | null;
  limit_value: number | null;
  remaining_value: number | null;
  used_percent: number | null;
  unit: string;
  burn_rate_per_hour: number | null;
  estimated_depletion_at: string | null;
  resets_at: string | null;
  source_kind: string;
  observed_at: string;
  confidence_tier?: ConfidenceTier;
  confidence_label?: string;
  evidence_state?: EvidenceState;
  evidence_reason?: string | null;
  probe_warning?: { evidence_state?: string; evidence_reason?: string; observed_at?: string; error_kind?: string } | null;
  extra: Record<string, any>;
}

export interface QuotaAccount {
  account_id: string;
  platform: string;
  display_name: string;
  plan_type: string;
  billing_mode: string;
  currency: string;
  monthly_budget: number | null;
  linked_agents: string[];
  quota_source: string;
  reachable?: boolean;
  query_kind?: string;
  query_via?: string;
  query_note?: string;
  has_live_snapshot?: boolean;
  tokens_24h: number;
  tokens_month: number;
  cost_month_usd: number;
  severity: 'ok' | 'warning' | 'critical';
  windows: QuotaWindow[];
  is_subscription?: boolean;
  monthly_fee?: number;
  fee_currency?: string;
  fee_configured?: boolean;
  active_from?: string | null;
  active_to?: string | null;
  subscription_status?: string | null;
  billing_note?: string | null;
  console_url?: string | null;
  confidence_tier?: ConfidenceTier;
  confidence_label?: string;
  evidence_state?: EvidenceState;
  evidence_reason?: string | null;
}

export interface SubscriptionRoiItem {
  account_id: string;
  display_name: string;
  platform: string;
  linked_agents: string[];
  monthly_fee: number;
  fee_currency: 'USD' | 'CNY' | 'AUD' | string;
  monthly_fee_usd: number;
  fee_configured: boolean;
  active_from: string | null;
  active_to: string | null;
  subscription_status: string;
  billing_note: string;
  console_url?: string | null;
  renewal_plan?: { target_label?: string; target_monthly_fee?: number; target_currency?: string; switch_date?: string } | null;
  billing_periods: { label?: string; start: string; end?: string | null; monthly_fee?: number; total_net?: number; currency?: string }[];
  active_overlap_days: number;
  period_fixed_usd: number;
  period_direct_shadow_usd?: number;
  period_credit_covered_usd?: number;
  period_shadow_usd: number;
  period_cache_savings_usd: number;
  period_tokens: number;
  period_requests: number;
  net_savings_usd: number;
  roi_multiple: number | null;
  effective_per_1m_usd: number | null;
  shadow_per_1m_usd: number | null;
  verdict: 'worth_it' | 'break_even' | 'overpaying' | 'unconfigured' | 'inactive';
}

export interface CreditPoolGrant {
  grant_id: string;
  label: string;
  amount_usd: number;
  used_usd: number;
  remaining_usd: number;
  start: string;
  end: string;
  source_subscription: string | null;
  expired: boolean;
}

export interface CreditPoolStatus {
  account_id: string;
  display_name: string;
  source_subscription: string | null;
  total_granted_usd: number;
  used_usd: number;
  remaining_usd: number;
  used_percent: number;
  overflow_cash_usd: number;
  earliest_start: string;
  expires_at: string;
  elapsed_days: number;
  active_days: number;
  days_remaining: number;
  daily_burn_calendar_usd: number;
  daily_burn_active_usd: number;
  projected_additional_before_expiry_usd: number;
  projected_overflow_before_expiry_usd: number;
  projected_unused_at_expiry_usd: number;
  post_expiry_monthly_est_usd: number;
  grants: CreditPoolGrant[];
}

export interface DecisionForecastItem {
  id: string;
  account_id: string;
  title: string;
  switch_date?: string | null;
  severity: 'warning' | 'info';
  current_monthly_usd?: number;
  target_monthly_usd?: number;
  monthly_saving_usd?: number;
  annual_saving_usd?: number;
  hist_monthly_equiv_usd?: number;
  current_projected_roi?: number | null;
  target_projected_roi?: number | null;
  remaining_usd?: number;
  total_granted_usd?: number;
  days_remaining?: number;
  daily_burn_usd?: number;
  projected_overflow_usd?: number;
  post_expiry_monthly_est_usd?: number;
}

export interface CostAnalysis {
  fixed_subscription_usd: number;
  api_actual_usd: number;
  api_credit_covered_usd?: number;
  total_cash_usd: number;
  direct_subscription_shadow_usd?: number;
  subscription_shadow_usd: number;
  configured_subscription_shadow_usd: number;
  all_api_equiv_usd: number;
  subscription_net_savings_usd: number;
  overall_sub_roi_multiple: number | null;
  unconfigured_subscriptions: number;
  span_days: number;
  exchange_rate_aud_per_usd: number;
  cash_structure: { fixed_pct: number; api_pct: number };
  workload_structure: {
    sub_tokens: number;
    credit_tokens?: number;
    api_tokens: number;
    sub_requests: number;
    credit_requests?: number;
    api_requests: number;
    sub_token_pct: number;
    credit_token_pct?: number;
    api_token_pct: number;
  };
  unit_cost_per_1m: {
    sub_effective_usd: number | null;
    api_actual_usd: number | null;
    sub_shadow_usd: number | null;
  };
  subscriptions: SubscriptionRoiItem[];
  credit_pools?: CreditPoolStatus[];
  decision_forecasts?: DecisionForecastItem[];
}

export interface ActiveTaskSummary {
  task_id: string;
  agent_id: string;
  sub_agent_id: string | null;
  sub_agent_name: string | null;
  trigger_source: string;
  title: string;
  status: string;
  model: string;
  thinking_effort: string | null;
  task_tokens: number;
  task_cost_usd: number;
  context_tokens: number;
  context_window: number | null;
  context_fill_pct: number | null;
  last_active_at: string | null;
}

export interface AgentCard {
  agent_id: string;
  display_name: string;
  member_agent_ids: string[];
  installed?: boolean;
  has_history?: boolean;
  status: 'running' | 'idle' | 'offline';
  running_task_count: number;
  active_tasks: ActiveTaskSummary[];
  current_task: ActiveTaskSummary | null;
  today_tokens: number;
  today_cost_usd: number;
  period_tokens: number;
  period_cost_usd: number;
  period_api_cost_usd?: number;
  period_sub_equiv_usd?: number;
  billing_type?: 'subscription' | 'api' | 'mixed';
  period_requests: number;
  period_tasks: number;
  cache_hit_rate: number;
  token_buckets?: {
    input_uncached: number;
    cache_read: number;
    cache_write: number;
    output_total: number;
    reasoning_tokens: number;
  };
  sparkline?: number[];
  last_updated_at: string | null;
  sub_roles: { name: string; tokens: number; last_model: string | null; last_at: string | null }[];
  model_pools?: { pool: string; tokens: number; share_pct: number; cost_usd: number; requests: number }[];
}

export interface DiagnosticAffectedItem {
  task_id: string;
  title: string;
  agent_id: string;
  model: string;
  detail_metric: string;
  tokens: number;
  cost_usd: number;
}

export interface DiagnosticFinding {
  id: string;
  title: string;
  category: string;
  severity: 'critical' | 'warning' | 'info' | 'good';
  score_impact: number;
  headline: string;
  metric_value: string;
  benchmark: string;
  wasted_tokens: number;
  potential_savings_usd: number;
  explanation: string;
  recommendation: string;
  affected_items: DiagnosticAffectedItem[];
}

export interface UnpricedModelItem {
  model: string;
  raw_models: string[];
  agents: string[];
  requests: number;
  total_tokens: number;
  fallback_cost_usd: number;
}

export interface TaskTimeWindow {
  start_at: string | null;
  end_at: string | null;
}

export interface HistoricalBackfillItem {
  task_id: string;
  agent_id: string;
  source_kind: string;
  raw_tokens_used: number;
  inherited_base_tokens: number;
  effective_tokens: number;
  is_fork_adjusted: boolean;
  fork_parent_task_id: string | null;
  model_raw: string;
  model_canonical: string;
  estimated_cost_usd: number;
  title: string;
  workspace_path: string | null;
  project_name: string;
  parent_task_id: string | null;
  trigger_source: string;
  created_at: string;
  updated_at: string;
  local_date: string;
  note: string;
}

export interface HistoricalBackfillSummary {
  source_kind: string;
  thread_count: number;
  fork_adjusted_threads: number;
  raw_tokens_used: number;
  deducted_inherited_tokens: number;
  effective_tokens: number;
  estimated_cost_usd: number;
  items: HistoricalBackfillItem[];
  enabled?: boolean;
  preview?: {
    eligible_threads: number;
    skipped_existing_threads: number;
    fork_adjusted_threads: number;
    raw_tokens_used: number;
    deducted_inherited_tokens: number;
    effective_tokens: number;
    estimated_cost_usd: number;
    items: HistoricalBackfillItem[];
  } | null;
}

export interface SkydiveWindowItem {
  window_id: string;
  account_id: string;
  scope_id: string;
  start_at: string;
  end_at: string;
  local_date: string;
  task_count: number;
  history_item_count: number;
  kinds?: Record<string, number>;
  quota_before_pct: number | null;
  quota_after_pct: number | null;
  raw_delta_pct: number | null;
  concurrent_codex_tokens: number;
  concurrent_codex_equiv_usd: number;
  concurrent_codex_est_pct: number;
  skydive_delta_pct: number | null;
  est_sub_cash_alloc_usd: number;
  est_equiv_usd_low: number;
  est_equiv_usd_high: number;
  calibration_note: string;
  updated_at: string;
}

export interface SkydiveTaskItem {
  task_id: string;
  window_id: string;
  scope_id: string;
  title: string;
  request_preview: string;
  created_at: string;
  updated_at: string;
  local_date: string;
  wire_bytes: number;
  history_item_count: number;
}

export interface SkydiveObservationSummary {
  available?: boolean;
  database_count?: number;
  source_kind: string;
  window_count: number;
  task_count: number;
  history_item_count: number;
  total_skydive_delta_pct: number;
  total_est_sub_cash_alloc_usd: number;
  total_est_equiv_usd_low: number;
  total_est_equiv_usd_high: number;
  last_synced_at: string | null;
  windows: SkydiveWindowItem[];
  tasks: SkydiveTaskItem[];
}

export interface BundleSkydiveSummary {
  source_kind: string;
  matched_task_count: number;
  window_count: number;
  window_total_tasks: number;
  window_skydive_delta_pct: number;
  attributed_delta_pct: number;
  est_sub_cash_alloc_usd: number;
  est_equiv_usd_low: number;
  est_equiv_usd_high: number;
  windows: {
    window_id: string;
    start_at: string;
    end_at: string;
    local_date: string;
    matched_tasks: number;
    window_total_tasks: number;
    matched_ratio: number;
    history_item_count: number;
    quota_before_pct: number | null;
    quota_after_pct: number | null;
    skydive_delta_pct: number | null;
    est_sub_cash_alloc_usd: number;
    est_equiv_usd_low: number;
    est_equiv_usd_high: number;
    calibration_note: string;
  }[];
}

export interface DiagnosticsResponse {
  range: { start_date: string; end_date: string };
  exchange_rate_cny_per_usd: number;
  health_score: number;
  grade: string;
  summary: {
    critical_count: number;
    warning_count: number;
    total_findings: number;
    potential_savings_usd: number;
    analyzed_requests: number;
    analyzed_tasks: number;
    analyzed_tokens: number;
  };
  radar_scores: { name: string; score: number }[];
  findings: DiagnosticFinding[];
  unpriced_models?: UnpricedModelItem[];
  efficiency_scatter: {
    task_id: string;
    title: string;
    agent_id: string;
    model: string;
    requests: number;
    total_tokens: number;
    cost_usd: number;
    cache_hit_rate: number;
    overhead_pct: number;
  }[];
  context_latency_buckets: {
    bucket: string;
    requests: number;
    avg_duration_s: number;
    cache_hit_rate: number;
  }[];
}

export interface OverviewResponse {
  range: { start_date: string; end_date: string; today: string; timezone: string };
  all_time?: {
    earliest_date: string;
    total_tokens: number;
    total_cost_usd: number;
    requests: number;
    tasks: number;
    active_days: number;
  };
  diagnostics_summary?: {
    health_score: number;
    grade: string;
    summary: DiagnosticsResponse['summary'];
    radar_scores: { name: string; score: number }[];
    top_findings: DiagnosticFinding[];
    unpriced_models?: UnpricedModelItem[];
  };
  server_time: string;
  last_updated_at: string;
  exchange_rate_cny_per_usd: number;
  kpi: {
    running_agents: number;
    running_tasks: number;
    requests: number;
    errors: number;
    input_uncached: number;
    cache_read: number;
    cache_write: number;
    output_total: number;
    reasoning_tokens: number;
    total_tokens: number;
    cache_hit_rate: number;
    cache_savings_usd: number;
    total_cost_usd: number;
    api_cost_usd: number;
    api_credit_covered_usd?: number;
    subscription_equiv_usd: number;
    fixed_subscription_usd?: number;
    total_cash_usd?: number;
    subscription_net_savings_usd?: number;
    overhead_tokens: number;
    overhead_ratio: number;
    overhead_breakdown: Record<string, { tokens: number; requests: number; cost_usd: number }>;
    active_days: number;
    current_streak: number;
    longest_streak: number;
    peak_day: { date: string; total_tokens: number; cost_usd: number; requests: number } | null;
    heaviest_task: { task_id: string; title: string; agent_id: string; total_tokens: number; cost_usd: number } | null;
    active_duration_ms?: number;
    task_active_sum_ms?: number;
    wall_duration_ms?: number;
    focus_ratio_pct?: number | null;
    cost_provenance?: CostProvenance;
  };
  cost_analysis?: CostAnalysis;
  agents: AgentCard[];
  quotas: QuotaAccount[];
  timeseries: {
    granularity: 'hourly' | 'daily' | 'weekly';
    buckets: string[];
    by_agent: Record<string, number[]>;
    by_model: Record<string, number[]>;
    by_token_bucket: Record<string, number[]>;
    total_tokens?: number[];
    cumulative_tokens?: number[];
    cost_usd: number[];
    fixed_sub_cost_usd?: number[];
    api_cost_usd?: number[];
    cash_cost_usd?: number[];
    sub_shadow_usd?: number[];
    all_api_equiv_usd?: number[];
  };
  top_models: {
    model: string;
    total_tokens: number;
    cache_hit_rate: number;
    cost_usd: number;
    requests: number;
    tasks: number;
  }[];
  heatmap: {
    date: string;
    total_tokens: number;
    cost_usd: number;
    requests: number;
    level: number;
  }[];
  heartbeats: {
    adapter_id: string;
    status: string;
    last_sync_at: string;
    age_seconds: number | null;
    events_ingested: number;
    error_message: string | null;
  }[];
  cache_miss_alerts: {
    task_id: string;
    title: string;
    agent_id: string;
    model: string;
    consecutive_zero_cache_turns: number;
    uncached_tokens_affected: number;
  }[];
}

export interface TaskDelegation {
  role: 'recipient' | 'origin';
  from_agent: string;
  from_label: string;
  bridge_ref: string;
  billing_note: string;
}

export interface TaskListItem {
  task_id: string;
  agent_id: string;
  agent_group: string;
  sub_agent_id: string | null;
  sub_agent_name: string | null;
  trigger_source: string;
  parent_task_id: string | null;
  title: string;
  status: string;
  project_name: string;
  workspace_path: string | null;
  compaction_count: number;
  started_at: string;
  last_active_at: string;
  ended_at: string | null;
  models: string[];
  model_count: number;
  input_uncached: number;
  cache_read: number;
  cache_write: number;
  output_total: number;
  reasoning_tokens: number;
  total_tokens: number;
  cache_hit_rate: number;
  cost_usd: number;
  api_cost_usd?: number;
  credit_covered_usd?: number;
  sub_equiv_usd?: number;
  billing_type?: 'subscription' | 'credit' | 'api' | 'mixed';
  cache_savings_usd: number;
  tool_calls: number;
  requests: number;
  child_count: number;
  children_tokens: number;
  delegation?: TaskDelegation | null;
  active_duration_ms?: number;
  wall_duration_ms?: number;
  focus_ratio_pct?: number | null;
  cost_provenance?: CostProvenance;
}

export interface TaskDetailResponse {
  task: {
    task_id: string;
    agent_id: string;
    sub_agent_id: string | null;
    sub_agent_name: string | null;
    trigger_source: string;
    parent_task_id: string | null;
    title: string;
    status: string;
    active_model: string | null;
    workspace_path: string | null;
    project_name: string;
    compaction_count: number;
    started_at: string;
    last_active_at: string;
    ended_at: string | null;
    delegation?: TaskDelegation | null;
  };
  totals: {
    input_uncached: number;
    cache_read: number;
    cache_write: number;
    output_total: number;
    reasoning_tokens: number;
    total_tokens: number;
    cache_hit_rate: number;
    cost_usd: number;
    cache_savings_usd: number;
    requests: number;
    errors: number;
    tool_calls: number;
    total_llm_duration_ms: number;
    active_duration_ms?: number;
    wall_duration_ms?: number;
    focus_ratio_pct?: number | null;
    cost_provenance?: CostProvenance;
  };
  model_breakdown: {
    model: string;
    provider: string;
    requests: number;
    input_uncached: number;
    cache_read: number;
    cache_write: number;
    output_total: number;
    reasoning_tokens: number;
    total_tokens: number;
    share_pct: number;
    cache_hit_rate: number;
    cost_usd: number;
    cache_savings_usd: number;
    avg_duration_ms: number | null;
    efforts: string[];
  }[];
  overhead_breakdown: Record<string, number>;
  top_tools: { name: string; count: number }[];
  cache_miss_warning: boolean;
  max_zero_cache_streak: number;
  context_growth: {
    step: number;
    occurred_at: string;
    model: string;
    input_uncached: number;
    cache_read: number;
    output_total: number;
    context_tokens: number;
    context_window: number | null;
    is_compaction: boolean;
  }[];
  children: {
    task_id: string;
    title: string;
    agent_id: string;
    sub_agent_name: string | null;
    status: string;
    models: string[];
    total_tokens: number;
    cost_usd: number;
    requests: number;
  }[];
  turns: {
    step: number;
    event_id: string;
    task_id: string;
    is_child: boolean;
    occurred_at: string;
    model: string;
    model_raw: string;
    provider: string;
    call_category: string;
    thinking_effort: string | null;
    input_uncached: number;
    cache_read: number;
    cache_write: number;
    output_total: number;
    reasoning_tokens: number;
    total_tokens: number;
    cache_hit_rate: number;
    context_tokens: number | null;
    context_window: number | null;
    duration_ms: number | null;
    duration_quality: string;
    ttft_ms: number | null;
    decode_tps: number | null;
    status: string;
    stop_reason: string | null;
    tool_calls_count: number;
    tool_names: string[];
    cost_usd: number;
    pricing_tier: string;
  }[];
  turns_total?: number;
  turns_offset?: number;
  turns_has_more?: boolean;
}

export interface FreshnessResponse {
  server_time: string;
  last_updated_at: string;
  today: string;
  timezone: string;
  data_version: number;
  running_agents: number;
  running_tasks: number;
}

export interface ModelItem {
  model: string;
  providers: string[];
  agents: string[];
  requests: number;
  errors: number;
  error_rate: number;
  tasks: number;
  input_uncached: number;
  cache_read: number;
  cache_write: number;
  output_total: number;
  reasoning_tokens: number;
  total_tokens: number;
  share_pct: number;
  cache_hit_rate: number;
  cost_usd: number;
  api_cost_usd?: number;
  credit_covered_usd?: number;
  sub_equiv_usd?: number;
  billing_type?: 'subscription' | 'credit' | 'api' | 'mixed';
  cache_savings_usd: number;
  avg_duration_ms: number | null;
  avg_tps: number | null;
  efforts: string[];
}

export interface ProjectItem {
  project_name: string;
  workspace_path: string | null;
  agents: string[];
  models: string[];
  tasks: number;
  requests: number;
  total_tokens: number;
  share_pct: number;
  cache_hit_rate: number;
  cost_usd: number;
  api_cost_usd?: number;
  credit_covered_usd?: number;
  sub_equiv_usd?: number;
  billing_type?: 'subscription' | 'credit' | 'api' | 'mixed';
  cache_savings_usd: number;
  last_at: string | null;
}

export interface LiveEventItem {
  event_id: string;
  occurred_at: string;
  agent_id: string;
  agent_group: string;
  sub_agent_name: string | null;
  task_id: string;
  task_title: string;
  project_name: string;
  provider: string;
  model: string;
  model_raw: string;
  call_category: string;
  thinking_effort: string | null;
  input_uncached: number;
  cache_read: number;
  cache_write: number;
  output_total: number;
  reasoning_tokens: number;
  total_tokens: number;
  cache_hit_rate: number;
  context_tokens: number | null;
  context_window: number | null;
  duration_ms: number | null;
  duration_quality: string;
  ttft_ms: number | null;
  decode_tps: number | null;
  status: string;
  stop_reason: string | null;
  tool_calls_count: number;
  tool_names: string[];
  cost_usd: number;
  pricing_tier: string;
  error_message?: string | null;
}

export interface ErrorEventsResponse {
  range: { start_date: string; end_date: string };
  exchange_rate_cny_per_usd: number;
  total_errors: number;
  total_wasted_tokens: number;
  total_cost_usd: number;
  summary_groups: {
    agent_group: string;
    model: string;
    status: string;
    reason: string;
    count: number;
    wasted_tokens: number;
    cost_usd: number;
    latest_at: string;
  }[];
  events: {
    event_id: string;
    occurred_at: string;
    agent_id: string;
    agent_group: string;
    sub_agent_name: string | null;
    task_id: string;
    task_title: string;
    project_name: string;
    model: string;
    call_category: string;
    status: string;
    stop_reason: string | null;
    error_message: string | null;
    total_tokens: number;
    duration_ms: number | null;
    cost_usd: number;
    pricing_tier: string;
  }[];
  turns_total?: number;
  turns_offset?: number;
  turns_has_more?: boolean;
}

export interface FreshnessResponse {
  server_time: string;
  last_updated_at: string;
  today: string;
  timezone: string;
  data_version: number;
  running_agents: number;
  running_tasks: number;
}

export interface CostBreakdownModelItem {
  agent_group: string;
  sub_agent_name: string | null;
  account_id: string;
  account_name: string;
  provider: string;
  model: string;
  requests: number;
  tasks: number;
  input_uncached: number;
  cache_read: number;
  output_total: number;
  total_tokens: number;
  cache_hit_rate: number;
  cost_usd: number;
  share_pct: number;
}

export interface CostBreakdownTaskItem {
  task_id: string;
  title: string;
  agent_id: string;
  agent_group: string;
  sub_agent_name: string | null;
  project_name: string;
  trigger_source: string;
  models: string[];
  accounts: string[];
  requests: number;
  total_tokens: number;
  cache_hit_rate: number;
  cost_usd: number;
  share_pct: number;
  last_active_at: string;
}

export interface CostBreakdownResponse {
  range: { start_date: string; end_date: string };
  exchange_rate_cny_per_usd: number;
  cost_analysis: CostAnalysis;
  credit_pools?: CreditPoolStatus[];
  unpriced_models?: UnpricedModelItem[];
  api_summary: {
    cost_usd: number;
    requests: number;
    tasks: number;
    total_tokens: number;
  };
  api_models: CostBreakdownModelItem[];
  api_tasks: CostBreakdownTaskItem[];
  credit_summary?: {
    cost_usd: number;
    requests: number;
    tasks: number;
    total_tokens: number;
  };
  credit_models?: CostBreakdownModelItem[];
  credit_tasks?: CostBreakdownTaskItem[];
  sub_summary: {
    cost_usd: number;
    requests: number;
    tasks: number;
    total_tokens: number;
  };
  sub_models: CostBreakdownModelItem[];
  sub_tasks: CostBreakdownTaskItem[];
}

export interface TaskBundleSummary {
  bundle_id: string;
  name: string;
  description: string;
  task_ids: string[];
  exclude_task_ids?: string[];
  task_time_windows?: Record<string, TaskTimeWindow>;
  keyword_query: string;
  created_at: string;
  updated_at: string;
  matched_tasks: number;
  excluded_count?: number;
  sliced_count?: number;
  total_tokens: number;
  requests: number;
  api_cash_usd: number;
  credit_covered_usd: number;
  sub_equiv_usd: number;
  sub_cash_alloc_usd?: number;
  total_cash_usd?: number;
  total_equiv_usd: number;
  agents: string[];
}

export interface TaskBundleAnalyzeResponse {
  bundle: {
    bundle_id?: string;
    name: string;
    description?: string;
    task_ids?: string[];
    exclude_task_ids?: string[];
    task_time_windows?: Record<string, TaskTimeWindow>;
    keyword_query?: string;
  } | null;
  range: { start_date: string; end_date: string };
  exchange_rate_cny_per_usd: number;
  keywords: string[];
  exclude_task_ids?: string[];
  excluded_tasks?: {
    task_id: string;
    title: string;
    agent_group: string;
    project_name: string;
    workspace_path?: string;
  }[];
  task_time_windows?: Record<string, TaskTimeWindow>;
  totals: {
    matched_root_tasks: number;
    total_tasks_with_children: number;
    expanded_child_tasks: number;
    excluded_tasks_count?: number;
    time_sliced_tasks_count?: number;
    requests: number;
    errors: number;
    tool_calls: number;
    input_uncached: number;
    cache_read: number;
    cache_write: number;
    output_total: number;
    reasoning_tokens: number;
    total_tokens: number;
    cache_hit_rate: number;
    cache_savings_usd: number;
    api_cash_usd: number;
    credit_covered_usd: number;
    sub_equiv_usd: number;
    sub_cash_alloc_usd?: number;
    total_cash_usd?: number;
    sub_roi_multiple?: number | null;
    net_savings_usd?: number;
    total_equiv_usd: number;
    conversation_tokens: number;
    overhead_tokens: number;
    overhead_ratio: number;
    total_llm_duration_ms: number;
    first_active_at: string | null;
    last_active_at: string | null;
    active_days: number;
  };
  by_agent: {
    agent_group: string;
    tasks: number;
    requests: number;
    total_tokens: number;
    share_tokens_pct: number;
    cache_hit_rate: number;
    api_cash_usd: number;
    credit_covered_usd: number;
    sub_equiv_usd: number;
    sub_cash_alloc_usd?: number;
    total_cash_usd?: number;
    sub_roi_multiple?: number | null;
    total_equiv_usd: number;
  }[];
  by_model: {
    model: string;
    agent_group: string;
    account_id: string;
    account_name: string;
    requests: number;
    total_tokens: number;
    output_total: number;
    cache_hit_rate: number;
    api_cash_usd: number;
    credit_covered_usd: number;
    sub_equiv_usd: number;
    sub_cash_alloc_usd?: number;
    total_cash_usd?: number;
    total_equiv_usd: number;
  }[];
  daily_series: {
    date: string;
    requests: number;
    total_tokens: number;
    api_cash_usd: number;
    credit_covered_usd: number;
    sub_equiv_usd: number;
    sub_cash_alloc_usd?: number;
    total_cash_usd?: number;
    total_equiv_usd: number;
  }[];
  tasks: {
    task_id: string;
    title: string;
    agent_id: string;
    agent_group: string;
    sub_agent_name: string | null;
    project_name: string;
    workspace_path?: string;
    match_source: 'manual' | 'keyword' | 'both';
    time_window?: TaskTimeWindow | null;
    child_count: number;
    models: string[];
    requests: number;
    total_tokens: number;
    share_tokens_pct: number;
    cache_hit_rate: number;
    api_cash_usd: number;
    credit_covered_usd: number;
    sub_equiv_usd: number;
    sub_cash_alloc_usd?: number;
    total_cash_usd?: number;
    total_equiv_usd: number;
    first_active_at?: string | null;
    last_active_at: string | null;
  }[];
  backfill_summary?: {
    source_kind: string;
    thread_count: number;
    fork_adjusted_threads: number;
    raw_tokens_used: number;
    deducted_inherited_tokens: number;
    effective_tokens: number;
    estimated_cost_usd: number;
  } | null;
  backfill_tasks?: HistoricalBackfillItem[];
  skydive_summary?: BundleSkydiveSummary | null;
  skydive_tasks?: SkydiveTaskItem[];
}

export interface WorkLedgerSector {
  sector: string;
  work_count: number;
  segment_count: number;
  total_tokens: number;
  api_cash_usd: number;
  sub_cash_alloc_usd: number;
  total_cash_usd: number;
  equiv_api_usd: number;
  active_duration_ms?: number;
}

export interface WorkLedgerWorkItem {
  work_id: string;
  title: string;
  sector: string;
  agents: string[];
  segment_count: number;
  bridge_count: number;
  requests: number;
  total_tokens: number;
  api_cash_usd: number;
  sub_cash_alloc_usd: number;
  total_cash_usd: number;
  equiv_api_usd: number;
  fallback_tokens?: number;
  fallback_cost_usd?: number;
  fallback_share_pct?: number;
  active_duration_ms?: number;
  first_active_at?: string | null;
  last_active_at?: string | null;
  is_unclassified?: boolean;
}

export interface WorkLedgerSegment {
  segment_id: string;
  root_task_id: string;
  agent_id: string;
  title?: string;
  start_at: string;
  end_at: string;
  first_event_id?: string;
  event_count: number;
  total_tokens: number;
  api_cash_usd: number;
  sub_cash_alloc_usd: number;
  total_cash_usd: number;
  equiv_api_usd: number;
  active_duration_ms?: number;
  is_bridge_child?: boolean;
  bridge_origin_task_id?: string | null;
  matched_anchor?: string | null;
  matched_rule?: string | null;
  evidence_snippet?: string | null;
  evidence_locator?: Record<string, any> | null;
  confidence?: number;
}

export interface WorkLedgerOverrideItem {
  override_id: string;
  revision: number;
  action: 'reassign_segment' | 'split_session' | 'merge_work' | 'pin_rule' | 'rename_work' | 'undo' | string;
  payload: Record<string, any>;
  created_at: string;
  undone?: boolean;
}

export interface WorkLedgerResponse {
  run_id: string | null;
  revision: number;
  generated_at: string | null;
  stale?: boolean;
  refreshing?: boolean;
  range: { start_date: string; end_date: string };
  exchange_rate_cny_per_usd: number;
  totals: {
    event_count: number;
    total_tokens: number;
    api_cash_usd: number;
    sub_cash_alloc_usd: number;
    unlogged_sub_gap_usd: number;
    total_configured_cash_usd: number;
    off_ledger_sub_usd: number;
    all_cash_usd: number;
    equiv_api_usd: number;
    fallback_est_usd: number;
    fallback_tokens: number;
    conservation_diff_micro: number;
    conservation_ok: boolean;
    active_duration_ms?: number;
  };
  sectors: WorkLedgerSector[];
  items: WorkLedgerWorkItem[];
  months?: { month: string; total_tokens: number; api_cash_usd: number; sub_cash_alloc_usd: number; unlogged_sub_gap_usd: number; equiv_api_usd: number }[];
  codex_backfill?: { available?: boolean; threads?: number; effective_tokens?: number; note?: string } | null;
  override_count?: number;
}

export interface WorkLedgerItemDetailResponse {
  run_id: string;
  revision: number;
  item: WorkLedgerWorkItem;
  segments: WorkLedgerSegment[];
  overrides?: WorkLedgerOverrideItem[];
}
