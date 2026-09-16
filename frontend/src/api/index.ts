import axios from 'axios';

const API = axios.create({ baseURL: '/api' });

// Servers
export const getServers = () => API.get('/servers');
export const getServer = (id: number) => API.get(`/servers/${id}`);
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

// Deployments
export const getDeployments = () => API.get('/deployments');
export const scanDeployments = () => API.post('/deployments/scan');
export const scanSingleServer = (serverId: number) => API.post(`/deployments/scan/${serverId}`);
export const createDeployment = (data: any) => API.post('/deployments', data);
export const deleteDeployment = (id: number) => API.delete(`/deployments/${id}`);
export const getDeployYaml = (id: number) => API.get(`/deployments/${id}/yaml`);
export const getDeployProgress = (id: number) => API.get(`/deployments/${id}/progress`);

// v0.0.3 new deployment APIs
export const getDeploymentCurl = (id: number) => API.get(`/deployments/${id}/curl`);
export const triggerHealthCheck = (id: number) => API.post(`/deployments/${id}/health-check`);
export const getProbeStatus = (id: number) => API.get(`/deployments/${id}/probe`);
export const getAllHealth = () => API.get('/deployments/health-all');

// Image Versions
export const getImageVersions = () => API.get('/images');
export const createImageVersion = (data: any) => API.post('/images', data);
export const updateImageVersion = (id: number, data: any) => API.put(`/images/${id}`, data);
export const deleteImageVersion = (id: number) => API.delete(`/images/${id}`);

// Deploy logs SSE
export const getDeployLogsUrl = (id: number) => `/api/deployments/${id}/logs`;

// Templates
export const getTemplates = () => API.get('/templates');
export const getTemplate = (name: string) => API.get(`/templates/${name}`);
export const validateTemplate = (name: string, params: any) => API.post(`/templates/${name}/validate`, params);

// Consul
export const detectConsulAcl = (consulHost: string, consulPort: number = 8500) =>
  API.post('/consul/detect-acl', null, { params: { consul_host: consulHost, consul_port: consulPort } });
export const validateConsulToken = (consulHost: string, token: string, consulPort: number = 8500) =>
  API.post('/consul/validate-token', null, { params: { consul_host: consulHost, token, consul_port: consulPort } });

// Digital Twin
export const getDigitalTwin = () => API.get('/digital-twin');

// Code Audit Monitor
export const getCodeAuditMonitor = () => API.get('/code-audit/monitor');

export default API;
