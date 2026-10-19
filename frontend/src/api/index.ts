import axios from 'axios';
import type { Deployment } from '../types';

const API = axios.create({
  baseURL: '/api',
  // 无超时会让挂起的请求堆积（156 人并发下连接池耗尽）；15s 覆盖最慢的健康检查
  timeout: 15000,
});

// Servers
export const getServers = () => API.get('/servers');
export const createServer = (data: any) => API.post('/servers', data);
export const updateServer = (id: number, data: any) => API.put(`/servers/${id}`, data);
export const deleteServer = (id: number) => API.delete(`/servers/${id}`);
export const getServerGpuStatus = (id: number) => API.get(`/servers/${id}/gpu-status`);
export const serverHealthCheck = (id: number) => API.post(`/servers/${id}/health-check`);
export const serverDetectGpu = (id: number) => API.post(`/servers/${id}/detect-gpu`);
export const serverAutoSetup = (id: number, data: { ssh_password: string; ssh_port: number }) => API.post(`/servers/${id}/auto-setup`, data);

// Models
export const getModels = () => API.get('/models');
export const createModel = (data: any) => API.post('/models', data);
export const updateModel = (id: number, data: any) => API.put(`/models/${id}`, data);
export const deleteModel = (id: number) => API.delete(`/models/${id}`);

// Model locations / VRAM / GPU estimate
export interface ModelLocationPayload {
  id: number;
  server_id: number;
  path: string;
  source: string;
  size_bytes: number | null;
  verified: boolean;
  last_seen_at?: string | null;
  updated_at?: string | null;
}
export const getModelLocations = (modelId: number) =>
  API.get<ModelLocationPayload[]>(`/models/${modelId}/locations`);
export const createModelLocation = (
  modelId: number,
  data: { server_id: number; path: string; source?: string; size_bytes?: number | null },
) => API.post(`/models/${modelId}/locations`, data);
export const deleteModelLocation = (modelId: number, locationId: number) =>
  API.delete(`/models/${modelId}/locations/${locationId}`);
export const discoverModelOnServer = (modelId: number, serverId: number) =>
  API.post(`/models/${modelId}/discover`, null, { params: { server_id: serverId } });
export const patchModelVram = (
  modelId: number,
  data: { weight_bytes?: number | null; vram_overhead_gb?: number | null; vram_override_gb?: number | null },
) => API.patch(`/models/${modelId}/vram`, data);
export interface GpuEstimateEntry {
  gpu_name: string;
  gpu_name_raw?: string | null;
  gpu_memory_mi: number | null;
  gpu_memory_gb: number | null;
  server_ids: number[];
  cards: number | null;
  needed_vram_gb: number;
  basis: string;
  reason?: string | null;
}
export interface GpuEstimatesResponse {
  model_id: number;
  name: string;
  weight_bytes: number | null;
  weight_source?: 'user' | 'measured' | null;
  estimates: GpuEstimateEntry[];
  reason?: string;
}
export const getModelGpuEstimates = (modelId: number, refresh = false) =>
  API.get<GpuEstimatesResponse>(`/models/${modelId}/gpu-estimates`, {
    params: refresh ? { refresh: 1 } : undefined,
  });

// Deployments
export const getDeployments = () => API.get('/deployments');
export const scanSingleServer = (serverId: number) => API.post(`/deployments/scan/${serverId}`);
export const createDeployment = (data: any) => API.post('/deployments', data);
export const deleteDeployment = (id: number) => API.delete(`/deployments/${id}`);
export const getDeployYaml = (id: number) => API.get(`/deployments/${id}/yaml`);
export const getDeployProgress = (id: number) => API.get(`/deployments/${id}/progress`);

// R1 连接信息卡
export interface ConnectionCard {
  service_name: string;
  service_type: string;
  base_url: string;
  model_name: string;
  has_api_key: boolean;
  api_key_masked: string;
  api_key_hint: string;
  protocol: string;
  host: string;
  port: number;
}
export const getConnectionCard = (id: number) =>
  API.get<ConnectionCard>(`/deployments/${id}/connection-card`);
export const getConnectionCards = () =>
  API.get<{ cards: ConnectionCard[] }>('/connection-cards');
export const updateDeploymentApiKey = (id: number, apiKey: string) =>
  API.put(`/deployments/${id}/api-key`, { api_key: apiKey });
export const updateDeploymentVisibility = (id: number, visibility: 'public' | 'internal') =>
  API.put(`/deployments/${id}/visibility`, { visibility });

// 克隆部署
export interface CloneDeployRequest {
  target_server_id: number;
  service_name?: string;
  gpus?: string;            // 形如 "0,1"；空则自动选空闲 GPU
  port?: number | null;     // 空 = 复用源端口，占用则 +1 探测
  preview_only?: boolean;
}
export interface CloneDeployPreview {
  service_name: string;
  server_id: number;
  model_id: number;
  image: string;
  port: number;
  gpus: string;
  template_name: string;
  service_type: string;
  extra_env: Record<string, string | number | boolean>;
  source_service_name: string;
  source_server_id: number;
  target_server_name: string;
  _target_model_missing?: boolean;
  _source_model_path?: string;
}
export const cloneDeployment = (id: number, req: CloneDeployRequest) =>
  API.post<Deployment>(`/deployments/${id}/clone`, req);
export const previewCloneDeployment = (id: number, req: CloneDeployRequest) =>
  API.post<CloneDeployPreview>(`/deployments/${id}/clone`, { ...req, preview_only: true });

// 部署方案库（DeploymentSnapshot）
export interface DeploymentPlan {
  id: number;
  name: string;
  description: string;
  image: string;
  model_id: number | null;
  model_name: string;
  model_missing: boolean;
  source_model_path: string;
  port: number | null;
  gpu_count: number;
  template_name: string;
  service_type: string;
  extra_env: Record<string, string | number | boolean>;
  vllm_flags: Record<string, string | number | boolean>;
  source_deployment_id: number | null;
  source_service_name: string;
  source_server_id: number | null;
  source_server_name: string;
  yaml_content: string;
  created_at: string | null;
  updated_at: string | null;
}
export interface SavePlanRequest {
  deployment_id: number;
  name?: string;
  description?: string;
}
export interface DeployPlanRequest {
  target_server_id: number;
  service_name?: string;
  gpus?: string;
  port?: number | null;
  preview_only?: boolean;
}
export interface DeployPlanPreview extends CloneDeployPreview {
  snapshot_id?: number;
  snapshot_name?: string;
}
export const listDeploymentPlans = () => API.get<DeploymentPlan[]>('/deployment-snapshots');
export const saveDeploymentPlan = (req: SavePlanRequest) =>
  API.post<DeploymentPlan>('/deployment-snapshots', req);
export const deleteDeploymentPlan = (id: number) => API.delete(`/deployment-snapshots/${id}`);
export const previewDeployFromPlan = (id: number, req: DeployPlanRequest) =>
  API.post<DeployPlanPreview>(`/deployment-snapshots/${id}/deploy`, { ...req, preview_only: true });
export const deployFromPlan = (id: number, req: DeployPlanRequest) =>
  API.post<Deployment>(`/deployment-snapshots/${id}/deploy`, req);

// 标准方案（StandardProfile：模型×机型×镜像 → 验证过的部署参数）
export interface StandardProfile {
  id: number;
  model_id: number;
  model_name: string;
  gpu_type: string;
  image_ref: string;
  image_key: string;
  template_name: string;
  service_type: string;
  gpu_count: number;
  vllm_command: string[];
  vllm_flags: Record<string, unknown>;
  extra_env: Record<string, unknown>;
  extra_volumes: string[];
  is_vllm_serve_style: boolean;
  base_port: number;
  is_locked: boolean;
  source: string;
  success_count: number;
  last_success_at: string | null;
  verified: boolean;
  created_at: string | null;
  updated_at: string | null;
}
export interface MountCheck {
  source: string;
  target: string;
  kind: 'model' | 'key_dir' | 'extra';
  exists: boolean;
}
export interface CommandPreview {
  docker_run: string;
  yaml_content: string;
  mounts: MountCheck[];
  gpu_mode: string;
  warnings: string[];
  service_name: string;
  port: number;
  gpus: string;
  error?: string;
}
export interface StandardDeployPreview {
  profile_id: number;
  model_name: string;
  gpu_type: string;
  image: string;
  template_name: string;
  service_type: string;
  gpu_count: number;
  gpus: string;
  port: number;
  service_name: string;
  target_server: { id: number; name: string; ip: string };
  resolved_from: string;
  success_count: number | undefined;
  verified: boolean | undefined;
  vllm_command: string[];
  docker_run?: string;
  yaml_content?: string;
  mounts?: MountCheck[];
  mount_warnings?: string[];
  gpu_mode?: string;
  command_error?: string;
}
export interface StandardDeployRequest {
  model_id: number;
  profile_id?: number;
  gpu_type?: string;
  target_server_id?: number;
  service_name?: string;
  preview_only?: boolean;
}
export interface RecommendResult {
  found: boolean;
  needs_verification?: boolean;
  hint?: string;
  profile?: StandardProfile;
}
export const listStandardProfiles = (params?: { model_id?: number; gpu_type?: string }) =>
  API.get<StandardProfile[]>('/standard-profiles', { params });
export const getStandardProfile = (id: number) => API.get<StandardProfile>(`/standard-profiles/${id}`);
export const updateStandardProfile = (id: number, data: Partial<StandardProfile>) =>
  API.put<StandardProfile>(`/standard-profiles/${id}`, data);
export const lockStandardProfile = (id: number) =>
  API.post<StandardProfile>(`/standard-profiles/${id}/lock`);
export const unlockStandardProfile = (id: number) =>
  API.post<StandardProfile>(`/standard-profiles/${id}/unlock`);
export const deleteStandardProfile = (id: number) => API.delete(`/standard-profiles/${id}`);
export const recommendStandardProfile = (modelId: number) =>
  API.get<RecommendResult>(`/standard-profiles-recommend/${modelId}`);
export const previewStandardDeploy = (req: StandardDeployRequest) =>
  API.post<{ preview: StandardDeployPreview }>('/standard-deploy', { ...req, preview_only: true });
export const standardDeploy = (req: StandardDeployRequest) =>
  API.post<{ deployment: Deployment; preview: StandardDeployPreview }>('/standard-deploy', req);
export const profileCommandPreview = (
  profileId: number,
  req: { target_server_id?: number; gpus?: string; port?: number; service_name?: string; check_mounts?: boolean } = {},
) => API.post<CommandPreview>(`/standard-profiles/${profileId}/command-preview`, req);

// v0.0.3 new deployment APIs
export const getDeploymentCurl = (id: number) => API.get(`/deployments/${id}/curl`);
export const triggerHealthCheck = (id: number) => API.post(`/deployments/${id}/health-check`);

// Image Versions
export const getImageVersions = () => API.get('/images');
export const createImageVersion = (data: any) => API.post('/images', data);
export const updateImageVersion = (id: number, data: any) => API.put(`/images/${id}`, data);
export const deleteImageVersion = (id: number) => API.delete(`/images/${id}`);

export interface ImageLocationPayload {
  id: number;
  image_id: number;
  server_id: number;
  image_ref: string;
  source: string;
  size_bytes?: number | null;
  verified?: boolean;
  server_name?: string;
  server_ip?: string;
  last_seen_at?: string | null;
  updated_at?: string | null;
}

export const getImageLocations = (imageId: number) =>
  API.get<ImageLocationPayload[]>(`/images/${imageId}/locations`);
export const createImageLocation = (
  imageId: number,
  data: { server_id: number; image_ref: string; source?: string; size_bytes?: number },
) => API.post(`/images/${imageId}/locations`, data);
export const deleteImageLocation = (imageId: number, locationId: number) =>
  API.delete(`/images/${imageId}/locations/${locationId}`);
export const discoverImageLocations = (imageId: number) =>
  API.post(`/images/${imageId}/discover`, null, { timeout: 180000 });
export const discoverRuntimeImages = (serverId?: number) =>
  API.post('/images/discover-runtime', null, {
    params: serverId ? { server_id: serverId } : {},
    timeout: 180000,
  });

// Deploy logs SSE
export const getDeployLogsUrl = (id: number) => `/api/deployments/${id}/logs`;

// Templates
export const getTemplates = () => API.get('/templates');

// v0.0.4: vLLM Recipes + external download tasks
export interface RecipeBrief {
  slug: string;
  provider?: string;
  title?: string;
  description?: string;
  tasks?: string[];
  difficulty?: string;
  parameter_count?: string;
  min_vllm_version?: string;
  context_length?: number;
  min_vram_gb?: number | null;
  hardware_verified?: string[];
  fetched_at?: string;
}

export interface RecipeSuggestion {
  slug: string;
  server_id: number;
  server_name: string;
  gpu_name?: string;
  gpu_memory_gb?: number | null;
  gpu_count_total?: number;
  variant: string;
  variant_description?: string;
  precision?: string;
  image: string;
  image_tag: string;
  image_on_server?: boolean;
  local_image_alternatives?: { image: string; tag: string; image_id?: number; satisfies_min_version?: boolean; note?: string }[];
  image_warnings?: string[];
  model_source: { hub: string; repo_id: string; url: string; note?: string };
  model_name: string;
  cards?: number | null;
  cards_basis?: string;
  vllm_args: string[];
  selected_features: string[];
  available_features: string[];
  compatible_strategies?: string[];
  hardware_gaps: string[];
  context_length?: number;
  min_vllm_version?: string;
}

export interface DownloadTaskInfo {
  id: number;
  kind: 'model' | 'image';
  server_id: number;
  server_name?: string;
  source_ref: string;
  dest_path?: string | null;
  status: 'pending' | 'running' | 'done' | 'failed' | 'canceled';
  progress: number;
  log_tail?: string | null;
  error?: string | null;
  created_at?: string;
  updated_at?: string;
}

export const getRecipes = (params?: { provider?: string; search?: string; refresh?: boolean }) =>
  API.get<{ recipes: RecipeBrief[]; providers: string[]; error?: string }>('/recipes', { params, timeout: 120000 });
export const getRecipe = (slug: string) => API.get(`/recipes/${slug}`);
export const getRecipeSuggestion = (
  slug: string,
  serverId: number,
  params?: { variant?: string; features?: string },
) => API.get<RecipeSuggestion>(`/recipes/${slug}/suggestion`, { params: { server_id: serverId, ...params } });

export const listDownloadTasks = (params?: { server_id?: number; kind?: string; active_only?: boolean }) =>
  API.get<{ tasks: DownloadTaskInfo[] }>('/download-tasks', { params });
export const createDownloadTask = (data: { kind: 'model' | 'image'; server_id: number; source_ref: string; dest_parent?: string }) =>
  API.post<{ task: DownloadTaskInfo; duplicated: boolean }>('/download-tasks', data);
export const getDownloadTask = (id: number) => API.get<DownloadTaskInfo>(`/download-tasks/${id}`);
export const cancelDownloadTask = (id: number) => API.delete(`/download-tasks/${id}`);

// Consul
export const detectConsulAcl = (consulHost: string, consulPort: number = 8500) =>
  API.post('/consul/detect-acl', null, { params: { consul_host: consulHost, consul_port: consulPort } });

// Digital Twin
export const getDigitalTwin = () => API.get('/digital-twin', { timeout: 90000 });

// Code Audit Monitor
export const getCodeAuditMonitor = () => API.get('/code-audit/monitor');

// Agent
const agentTimeout = { timeout: 60000 };

export const getAgentConversations = () => API.get('/agent/conversations', agentTimeout);
export const createAgentConversation = (title = '新对话') => API.post('/agent/conversations', { title });
export const deleteAgentConversation = (id: number) => API.delete(`/agent/conversations/${id}`);
export const getAgentConversation = (id: number) => API.get(`/agent/conversations/${id}`, agentTimeout);
export const getAgentEvents = (id: number, afterId = 0) =>
  API.get(`/agent/conversations/${id}/events`, { params: { after_id: afterId }, timeout: 60000 });
export const sendAgentMessage = (
  id: number,
  content: string,
  pageContext: Record<string, unknown> = {},
  formDraft: Record<string, unknown> | null = null,
) => API.post(`/agent/conversations/${id}/messages`, {
  content,
  page_context: pageContext,
  form_draft: formDraft,
});
export const confirmAgentAction = (actionId: number, confirmToken: string, idempotencyKey: string) =>
  API.post(`/agent/actions/${actionId}/confirm`, {
    confirm_token: confirmToken,
    idempotency_key: idempotencyKey,
  });
export const cancelAgentAction = (actionId: number) =>
  API.post(`/agent/actions/${actionId}/cancel`, { reason: 'user_cancelled' });
export const getAgentStreamUrl = (id: number, afterId = 0) =>
  `/api/agent/conversations/${id}/stream?after_id=${afterId}`;

export default API;
