export type Server = {
  id: number;
  name: string;
  ip: string;
  ssh_user: string;
  ssh_password: string | null;
  ssh_port: number;
  ssh_key: string | null;
  status: string;
  gpu_count: number;
  gpu_available: number;
  created_at: string;
}

export type GpuInfo = {
  gpu: number;
  used: number;
  total: number;
  free: boolean;
}

export type Model = {
  id: number;
  name: string;
  path: string;
  key_path: string | null;
  gpu_required: number;
  size: string;
  created_at: string;
}

export type Deployment = {
  id: number;
  service_name: string;
  server_id: number;
  model_id: number;
  model_name: string;
  image: string;
  port: number;
  gpus: string;
  status: string;
  yaml_content: string;
  from_source: string;
  detected_model_name: string;
  // v0.0.3 new fields
  template_name: string;
  service_type: string;
  health_status: string;
  health_reachability?: string;
  health_url: string;
  api_key: string;
  protocol: string;
  probe_endpoint: string;
  consul_token_source?: string | null;
  created_at: string;
}

export type TemplateInfo = {
  category: string;
  name: string;
  yaml_path: string;
  metadata: {
    name: string;
    docker: string;
    type: string;
    description: string;
    support_models: string[];
    default_port: number;
    required_env: string[];
    optional_env: string[];
    default_env: Record<string, any>;
    gpu_min: number;
    tags: string[];
  };
}

export type TransferProgress = {
  transfer_id: string;
  model_name: string;
  source_path: string;
  target_path: string;
  total_bytes: number;
  transferred_bytes: number;
  total_gb: number;
  transferred_gb: number;
  speed_bps: number;
  speed_mbps: number;
  percent: number;
  status: string;
  error: string;
}

export type HealthCheckResult = {
  deploy_id: number;
  status: string;
  endpoint: string;
  service_type: string;
  protocol: string;
  response_time_ms: number;
  status_code: number;
  error: string;
  last_check: number;
  consecutive_failures: number;
  consecutive_successes: number;
}

export type DeploymentCurlRuntime = {
  source: string;
  model: string;
  api_key: string;
  protocol: string;
  listen_port_container: number;
  effective_host_port: number;
  network_mode: string;
  host_network: boolean;
  port_mapped: boolean;
  listen_bind_host?: string | null;
  tls_enabled: boolean;
  external_access_note: string;
  port_bindings_detail?: { container_port: string; host_port: number; host_ip: string }[];
  k8s_namespace?: string | null;
  k8s_pod?: string | null;
  k8s_container?: string | null;
};

export type DeploymentCurlResponse = {
  curl: string;
  health_url: string;
  service_type: string;
  model: string;
  meta_source: string;
  runtime: DeploymentCurlRuntime | null;
  access_host: string;
  access_port: number;
  protocol: string;
};

// Digital Twin Types
export type ModelServiceHistory = {
  timestamps: string[];
  qps: number[];
  tps: number[];
  concurrency: number[];
}

export type ModelService = {
  service_name: string;
  model: string;
  qps: number;
  tps: number;
  concurrency: number;
  request_count: number;
  token_speed: number;
  p95_latency: number;
  avg_generate_speed: number;
  kv_cache: number;
  running: number;
  tp_group: string | null;
  history: ModelServiceHistory;
}

export type GpuTwin = {
  index: number;
  name: string;
  memory_used: number;
  memory_total: number;
  gpu_util: number;
  kv_cache: number;
  temperature: number;
  power: number;
  services: ModelService[];
}

export type ServerTwin = {
  name: string;
  status: 'online' | 'offline' | 'warning';
  gpu_count: number;
  gpu_online: number;
  memory_used: number;
  memory_total: number;
  current_qps: number;
  current_tps: number;
  models: string[];
  gpus: GpuTwin[];
}

export type DigitalTwinData = {
  servers: ServerTwin[];
}

export type ResourceSummary = {
  total_gpus: number;
  gpu_utilization: number;
  total_memory_used: number;
  total_memory: number;
  current_requests: number;
  current_concurrency: number;
  current_tps: number;
  current_qps: number;
  token_output_speed: number;
  online_models: number;
}

export type FragmentAlert = {
  gpu_index: number;
  server_name: string;
  memory_remaining: number;
  suggestion: string;
}

export type ScheduleSuggestion = {
  type: 'migration' | 'scale_down' | 'consolidation' | 'idle';
  title: string;
  description: string;
  impact: 'high' | 'medium' | 'low';
}

export type CodeAuditServiceStatus = {
  name: string;
  model_name: string;
  url: string;
  host: string;
  port: number;
  running: number | null;
  waiting: number | null;
  request_total: number | null;
  grafana_url: string;
  status: 'ok' | 'no_metrics' | 'unreachable';
  error: string | null;
}

export type CodeAuditMonitorResponse = {
  updated_at: string;
  services: CodeAuditServiceStatus[];
}
