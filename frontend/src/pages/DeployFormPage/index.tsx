import React, { useState, useEffect, useRef } from 'react';
import { motion } from 'framer-motion';
import { Form, Select, Input, InputNumber, message, Modal, Card, Progress, Tag, Button, Table, Switch, Tooltip, Alert } from 'antd';
import { Rocket, FileText, Terminal, Cpu, Server as ServerIcon, Layers, CheckCircle, AlertCircle, Loader2, RefreshCw, Code, Activity, Copy } from 'lucide-react';
import { getServers, getModels, getDeployments, createDeployment, getServerGpuStatus, getImageVersions, getDeployProgress, getDeployYaml, getDeployLogsUrl, getTemplates, getDeploymentCurl, triggerHealthCheck, detectConsulAcl, getModelLocations, getModelGpuEstimates } from '../../api';
import type { Server, Model, GpuInfo, Deployment, TemplateInfo, DeploymentCurlResponse } from '../../types';
import { quoteAgentFormDraft } from '../../components/agent/useAgentPageContext';
import { copyToClipboard } from '../../utils/clipboard';

const { Option } = Select;

interface ImageVersion {
  id: number;
  name: string;
  version: string;
  image_url: string;
  is_latest: number;
}

const statusColorMap: Record<string, { bg: string; text: string }> = {
  running: { bg: 'rgba(16,185,129,0.1)', text: '#059669' },
  failed: { bg: 'rgba(239,68,68,0.1)', text: '#DC2626' },
  pending: { bg: 'rgba(245,158,11,0.1)', text: '#D97706' },
};

const deploySteps: Record<string, { label: string; icon: React.ReactNode }> = {
  initializing: { label: '初始化', icon: <Loader2 size={14} /> },
  check_gpu: { label: '校验 GPU', icon: <Cpu size={14} /> },
  check_port: { label: '检查端口', icon: <ServerIcon size={14} /> },
  check_model: { label: '检查模型', icon: <Layers size={14} /> },
  sync_model: { label: '同步模型 (rsync)', icon: <Layers size={14} /> },
  sync_model_done: { label: '模型就绪', icon: <CheckCircle size={14} /> },
  check_model_done: { label: '模型就绪', icon: <CheckCircle size={14} /> },
  sync_key: { label: '同步 Key', icon: <FileText size={14} /> },
  render_yaml: { label: '生成配置', icon: <FileText size={14} /> },
  upload_yaml: { label: '上传配置', icon: <ServerIcon size={14} /> },
  start_service: { label: '启动服务', icon: <Rocket size={14} /> },
  done: { label: '部署成功', icon: <CheckCircle size={14} /> },
  failed: { label: '部署失败', icon: <AlertCircle size={14} /> },
};

const serviceTypeOptions = [
  { label: 'Chat', value: 'chat' },
  { label: 'Embedding', value: 'embedding' },
  { label: 'Rerank', value: 'rerank' },
];

const DeployFormPage: React.FC = () => {
  const [form] = Form.useForm();
  const [servers, setServers] = useState<Server[]>([]);
  const [models, setModels] = useState<Model[]>([]);
  const [deployments, setDeployments] = useState<Deployment[]>([]);
  const [loading, setLoading] = useState(false);
  const [deploying, setDeploying] = useState(false);
  const [gpuList, setGpuList] = useState<GpuInfo[]>([]);
  const [imageVersions, setImageVersions] = useState<ImageVersion[]>([]);
  const [selectedServerId, setSelectedServerId] = useState<number | null>(null);
  const [yamlModalOpen, setYamlModalOpen] = useState(false);
  const [currentYaml, setCurrentYaml] = useState('');
  const [logModalOpen, setLogModalOpen] = useState(false);
  const [logLines, setLogLines] = useState<string[]>([]);
  const logEventSource = useRef<EventSource | null>(null);
  const logEndRef = useRef<HTMLDivElement | null>(null);
  // GPU 状态请求序号：快速切换服务器时丢弃慢的旧响应，防止显示别的服务器的卡
  const gpuFetchSeq = useRef(0);

  const [progressModalOpen, setProgressModalOpen] = useState(false);
  const [deployProgress, setDeployProgress] = useState(0);
  const [deployStatus, setDeployStatus] = useState<'pending' | 'running' | 'done' | 'failed'>('pending');
  const [deployStep, setDeployStep] = useState('');
  const [deployMessage, setDeployMessage] = useState('');
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 轮询代数：每次 startProgressPolling +1，关闭弹窗也 +1，
  // 在途的旧轮询 await 恢复后发现自己代数过期就不再续期/不再 setState
  const pollGenRef = useRef(0);

  // v0.0.3 new state
  const [templates, setTemplates] = useState<TemplateInfo[]>([]);
  const [selectedTemplate, setSelectedTemplate] = useState<string>('');
  const [selectedServiceType, setSelectedServiceType] = useState<string>('chat');
  const [apiKey, setApiKey] = useState<string>('');
  const [protocol, setProtocol] = useState<string>('http');
  const [consulHost, setConsulHost] = useState<string>('consul.internal');
  const [consulPort, setConsulPort] = useState<number>(8500);
  const [allowConsul, setAllowConsul] = useState<boolean>(false);
  const [autoDetectAcl, setAutoDetectAcl] = useState<boolean>(true);
  const [detectingAcl, setDetectingAcl] = useState(false);
  const [curlModalOpen, setCurlModalOpen] = useState(false);
  const [curlCommand, setCurlCommand] = useState('');
  const [curlPayload, setCurlPayload] = useState<DeploymentCurlResponse | null>(null);

  useEffect(() => {
    if (logEndRef.current) {
      logEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [logLines]);

  useEffect(() => {
    fetchData();
    fetchTemplates();
  }, []);

  useEffect(() => {
    return () => stopProgressPolling();
  }, []);

  // 日志 SSE 在组件卸载（切路由）时必须关闭：后端是 SSH docker logs --follow
  // (timeout=600s)，不关会挂 10 分钟占住 SSH 连接
  useEffect(() => {
    return () => {
      logEventSource.current?.close();
      logEventSource.current = null;
    };
  }, []);

  const startProgressPolling = (deployId: number) => {
    stopProgressPolling();
    const gen = ++pollGenRef.current;
    setProgressModalOpen(true);
    setDeployProgress(0);
    setDeployStatus('pending');
    setDeployStep('initializing');
    setDeployMessage('正在初始化部署...');
    // 连续失败计数：部署进程崩溃/后端重启时避免永久轮询
    let failures = 0;

    const poll = async () => {
      try {
        const res = await getDeployProgress(deployId);
        if (gen !== pollGenRef.current) return; // 已被新一轮轮询或用户关闭取代
        const p = res.data;
        failures = 0;
        setDeployProgress(p.percent || 0);
        setDeployStatus(p.status as 'pending' | 'running' | 'done' | 'failed');
        setDeployStep(p.step || '');
        setDeployMessage(p.message || '');

        if (p.status === 'done') {
          message.success('部署成功!');
          setProgressModalOpen(false);
          pollGenRef.current++; // 本轮结束，防 done 后续 setState
          fetchData();
          form.resetFields();
          return;
        }
        if (p.status === 'failed') {
          message.error(`部署失败: ${p.message}`);
          setProgressModalOpen(false);
          pollGenRef.current++;
          fetchData();
          return;
        }
      } catch (e) {
        if (gen !== pollGenRef.current) return;
        failures += 1;
        if (failures >= 10) {
          setDeployStatus('failed');
          setDeployMessage('进度查询连续失败，请到部署列表查看最终状态');
          message.error('部署进度查询失败（后端不可达或部署进程已中断）');
          return;
        }
      }
      pollTimerRef.current = setTimeout(poll, 1500);
    };
    poll();
  };

  const stopProgressPolling = () => {
    // 推进代数让在途请求醒来后自觉退出，同时清掉定时器
    pollGenRef.current++;
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  };

  const fetchData = async () => {
    setLoading(true);
    try {
      const [serverRes, modelRes, deployRes, imageRes] = await Promise.all([
        getServers(),
        getModels(),
        getDeployments(),
        getImageVersions(),
      ]);
      setServers(serverRes.data);
      setModels(modelRes.data);
      setDeployments(deployRes.data);
      setImageVersions(imageRes.data || []);
    } catch (e) {
      message.error('获取数据失败');
    } finally {
      setLoading(false);
    }
  };

  const fetchTemplates = async () => {
    try {
      const res = await getTemplates();
      setTemplates(res.data.templates || []);
    } catch (e) {
      // Templates may not be available yet
    }
  };

  const handleServerChange = async (serverId: number) => {
    setSelectedServerId(serverId);
    // 序号守卫：A→B 快速切换时，A 的慢响应不能覆盖 B 的 GPU 列表
    const seq = ++gpuFetchSeq.current;
    try {
      const res = await getServerGpuStatus(serverId);
      if (seq !== gpuFetchSeq.current) return;
      setGpuList(res.data.gpus || []);
    } catch (e) {
      if (seq !== gpuFetchSeq.current) return;
      setGpuList([]);
      message.error('获取GPU状态失败');
    }
  };

  const handleImageChange = (imageId: number) => {
    const selected = imageVersions.find((img) => img.id === imageId);
    if (selected) {
      form.setFieldsValue({ image: selected.image_url });
    }
  };

  const handleTemplateChange = (value: string) => {
    setSelectedTemplate(value);
    const tpl = templates.find((t) => t.name === value);
    if (tpl) {
      setSelectedServiceType(tpl.metadata.type || 'chat');
      form.setFieldsValue({ port: tpl.metadata.default_port || 34001 });
    }
  };

  const [modelEstimate, setModelEstimate] = useState<string>('');
  // 模型估算请求序号：快速切换模型 A→B 时丢弃 A 的慢响应，
  // 防止 B 选中状态下显示 A 的「本机已登记/预估 N 卡」提示
  const modelEstimateSeq = useRef(0);

  const handleModelChange = async (modelId: number) => {
    if (!modelId || !selectedServerId) {
      setModelEstimate('');
      return;
    }
    const seq = ++modelEstimateSeq.current;
    try {
      const [locRes, estRes] = await Promise.all([
        getModelLocations(modelId),
        getModelGpuEstimates(modelId).catch(() => null),
      ]);
      if (seq !== modelEstimateSeq.current) return;
      const parts: string[] = [];
      if (locRes.data.length > 0) {
        const onThis = locRes.data.find((l) => l.server_id === selectedServerId);
        if (onThis) {
          parts.push(`本机已登记: ${onThis.path}`);
        } else {
          parts.push(`已登记 ${locRes.data.length} 台服务器，本机未登记`);
        }
      } else {
        parts.push('无登记路径，将尝试同步');
      }
      if (estRes?.data?.estimates?.length) {
        // 找到当前服务器对应的机型，未匹配则取首条
        const all = estRes.data.estimates;
        const est = all.find((e) => e.server_ids.includes(selectedServerId)) || all[0];
        const weight = estRes.data.weight_bytes;
        const weightNote = weight
          ? `权重 ${Math.round(weight / 1e9)}GB${estRes.data.weight_source === 'measured' ? '（自动推断）' : ''}`
          : '权重未知';
        parts.push(
          est.cards === null
            ? `${weightNote} · 卡数未知（该机型显存未知）`
            : `${weightNote} · ${est.gpu_name || '未知机型'} 预估 ${est.cards} 卡 / 需 ${est.needed_vram_gb}GB`,
        );
        if (all.length > 1) {
          parts.push(`其他机型: ${all.slice(1, 4).map((e) => `${e.gpu_name || '未知'} ${e.cards ?? '?'}卡`).join(', ')}`);
        }
      }
      setModelEstimate(parts.join(' · '));
    } catch (e) {
      if (seq !== modelEstimateSeq.current) return;
      setModelEstimate('');
    }
  };

  const handleDetectConsulAcl = async () => {
    if (!consulHost) {
      message.warning('请先输入 Consul 地址');
      return;
    }
    setDetectingAcl(true);
    try {
      const res = await detectConsulAcl(consulHost, consulPort);
      if (res.data.success) {
        message.success('成功检测到 Consul ACL Token');
      } else {
        message.info('未能自动检测，将使用默认 Token');
      }
    } catch (e) {
      message.warning('检测失败，将使用默认 Token');
    } finally {
      setDetectingAcl(false);
    }
  };

  const handleShowCurl = async (id: number) => {
    try {
      const res = await getDeploymentCurl(id);
      const data = res.data as DeploymentCurlResponse;
      setCurlPayload(data);
      setCurlCommand(data.curl);
      setCurlModalOpen(true);
    } catch (e) {
      message.error('获取 CURL 命令失败');
    }
  };

  const handleHealthCheck = async (id: number) => {
    try {
      const res = await triggerHealthCheck(id);
      const hc = res.data.health_check;
      const status = hc?.status;
      const reach = hc?.reachability;
      if (status === 'healthy') {
        if (reach === 'internal') {
          message.warning(hc?.error || '健康（仅节点内可达），平台到外部的访问路径不通或未放行');
        } else {
          message.success('服务健康检查通过');
        }
      } else {
        message.warning(`服务状态: ${status}`);
      }
      fetchData();
    } catch (e: any) {
      message.error(`健康检查失败: ${e.response?.data?.detail || '未知错误'}`);
    }
  };

  const handleDeploy = async () => {
    let values: Record<string, unknown>;
    try {
      values = await form.validateFields();
    } catch {
      // antd 校验失败 reject 的是 error 对象而非 Error；不捕获会产生 unhandledrejection
      return;
    }
    const selectedGpus = values.gpus as string[] | undefined;

    if (!selectedGpus || selectedGpus.length === 0) {
      message.error('请选择GPU');
      return;
    }

    setDeploying(true);
    try {
      const res = await createDeployment({
        service_name: values.service_name,
        server_id: values.server_id,
        model_id: values.model_id,
        image: values.image,
        port: values.port,
        gpus: selectedGpus.join(','),
        // v0.0.3 new fields
        template_name: selectedTemplate,
        service_type: selectedServiceType,
        api_key: apiKey,
        protocol: protocol,
        consul_host: consulHost,
        consul_port: consulPort,
        allow_consul: allowConsul,
        // v0.0.6：默认 internal（不上监控页），勾选才公开
        visibility: values.monitor_visible ? 'public' : 'internal',
      });
      startProgressPolling(res.data.id);
    } catch (e: any) {
      message.error(e.response?.data?.detail || '部署失败');
    }
    setDeploying(false);
  };

  const handleViewYaml = async (id: number) => {
    try {
      const res = await getDeployYaml(id);
      setCurrentYaml(res.data.yaml || '无YAML内容');
      setYamlModalOpen(true);
    } catch (e) {
      message.error('获取YAML失败');
    }
  };

  const handleViewLogs = (id: number) => {
    setLogLines([]);
    setLogModalOpen(true);
    connectToLogStream(id);
  };

  const connectToLogStream = (id: number) => {
    if (logEventSource.current) {
      logEventSource.current.close();
    }
    const url = getDeployLogsUrl(id);
    const evtSource = new EventSource(url);
    logEventSource.current = evtSource;

    evtSource.onmessage = (event) => {
      setLogLines((prev) => [...prev, event.data]);
    };

    evtSource.onerror = () => {
      setLogLines((prev) => [...prev, '[ERROR] 连接断开']);
      evtSource.close();
    };
  };

  const handleCloseLogModal = () => {
    if (logEventSource.current) {
      logEventSource.current.close();
      logEventSource.current = null;
    }
    setLogModalOpen(false);
  };

  const statusIcon = (status: string) => {
    if (status === 'done') return <CheckCircle size={18} className="text-green-500" />;
    if (status === 'failed') return <AlertCircle size={18} className="text-red-500" />;
    return <Loader2 size={18} className="text-primary animate-spin" />;
  };

  const latestImage = imageVersions.find((img) => img.is_latest === 1);

  // 镜像列表是异步加载的，initialValues 在首渲时取不到值；
  // 用 effect 在列表到达后补默认选中（同步 image 地址字段），且不覆盖用户已填内容
  const imageDefaultAppliedRef = useRef(false);
  useEffect(() => {
    if (imageDefaultAppliedRef.current || !latestImage) return;
    imageDefaultAppliedRef.current = true;
    const cur = form.getFieldValue('image');
    const curId = form.getFieldValue('image_id');
    if (curId == null && !cur) {
      form.setFieldsValue({ image_id: latestImage.id, image: latestImage.image_url });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [latestImage]);

  // Group templates by category
  const templatesByCategory = templates.filter((tpl) => tpl.metadata.deployable).reduce<Record<string, TemplateInfo[]>>((acc, tpl) => {
    if (!acc[tpl.category]) acc[tpl.category] = [];
    acc[tpl.category].push(tpl);
    return acc;
  }, {});

  const columns = [
    {
      title: '服务名',
      dataIndex: 'service_name',
      key: 'service_name',
      render: (text: string) => <span className="font-medium" style={{ color: 'var(--text)' }}>{text}</span>,
    },
    {
      title: '服务器',
      dataIndex: 'server_id',
      key: 'server_id',
      render: (id: number) => {
        const server = servers.find((s) => s.id === id);
        return server ? (
          <span className="flex items-center gap-1.5">
            <ServerIcon size={14} className="text-text-muted" />
            {server.name}
          </span>
        ) : id;
      },
    },
    {
      title: 'GPU',
      dataIndex: 'gpus',
      key: 'gpus',
      render: (text: string) => (
        <span className="flex items-center gap-1.5">
          <Cpu size={14} className="text-text-muted" />
          {text}
        </span>
      ),
    },
    {
      title: '类型',
      dataIndex: 'service_type',
      key: 'service_type',
      render: (type: string) => {
        const colors: Record<string, string> = {
          chat: 'blue',
          embedding: 'green',
          rerank: 'orange',
        };
        return <Tag color={colors[type] || 'default'}>{type}</Tag>;
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      render: (status: string) => {
        const colors = statusColorMap[status] || { bg: 'rgba(107,114,128,0.1)', text: '#6B7280' };
        return (
          <span
            className="inline-flex items-center px-2.5 py-1 rounded-lg text-xs font-medium"
            style={{ background: colors.bg, color: colors.text }}
          >
            {status}
          </span>
        );
      },
    },
    { title: 'Port', dataIndex: 'port', key: 'port' },
    {
      title: '操作',
      key: 'action',
      render: (_: any, record: Deployment) => (
        <span className="flex flex-wrap gap-1">
          <Tooltip title="查看配置">
            <Button type="text" size="small" icon={<FileText size={14} />} onClick={() => handleViewYaml(record.id)} />
          </Tooltip>
          <Tooltip title="日志">
            <Button type="text" size="small" icon={<Terminal size={14} />} onClick={() => handleViewLogs(record.id)} />
          </Tooltip>
          <Tooltip title="健康检查">
            <Button type="text" size="small" icon={<Activity size={14} />} onClick={() => handleHealthCheck(record.id)} />
          </Tooltip>
          <Tooltip title="CURL">
            <Button type="text" size="small" icon={<Code size={14} />} onClick={() => handleShowCurl(record.id)} />
          </Tooltip>
        </span>
      ),
    },
  ];

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.35 }}
      className="page-fade-in"
    >
      {/* Page Header */}
      <div className="mb-8">
        <div className="flex items-center gap-3 mb-2">
          <div className="w-10 h-10 rounded-xl bg-primary/[0.10] flex items-center justify-center">
            <Rocket size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>
              创建部署
            </h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              配置部署参数，快速部署您的 AI 模型服务
            </p>
          </div>
        </div>
      </div>

      {/* Deploy Form Card */}
      <motion.div
        whileHover={{ y: -2 }}
        transition={{ duration: 0.2 }}
        className="mb-10"
      >
        <Card
          className="border border-border"
          style={{
            borderRadius: '24px',
            background: 'var(--bg-card)',
            boxShadow: '0 2px 12px rgba(0,0,0,0.04), 0 1px 3px rgba(0,0,0,0.03)',
          }}
        >
          <Form form={form} layout="vertical" style={{ maxWidth: 720 }} initialValues={{ image_id: latestImage?.id }}>
            <div className="grid grid-cols-2 gap-x-6">
              <Form.Item name="service_name" label="服务名" rules={[{ required: true, message: '请输入服务名' }]}>
                <Input placeholder="例: hn-chat-v4" />
              </Form.Item>

              <Form.Item name="server_id" label="目标服务器" rules={[{ required: true, message: '请选择服务器' }]}>
                <Select placeholder="选择服务器" onChange={handleServerChange}>
                  {servers.map((s) => (
                    <Option key={s.id} value={s.id}>{s.name} ({s.ip})</Option>
                  ))}
                </Select>
              </Form.Item>
            </div>

            <div className="grid grid-cols-2 gap-x-6">
              <Form.Item name="model_id" label="模型" rules={[{ required: true, message: '请选择模型' }]} extra={modelEstimate || undefined}>
                <Select placeholder="选择模型" onChange={handleModelChange}>
                  {models.map((m) => (
                    <Option key={m.id} value={m.id}>{m.name} ({m.size}, 需要 {m.gpu_required} 卡)</Option>
                  ))}
                </Select>
              </Form.Item>

              <Form.Item name="image_id" label="选择镜像">
                <Select placeholder="选择镜像版本" onChange={handleImageChange}>
                  {imageVersions.map((img) => (
                    <Option key={img.id} value={img.id}>
                      {img.name} ({img.version}){img.is_latest ? ' [最新]' : ''}
                    </Option>
                  ))}
                </Select>
              </Form.Item>
            </div>

            <Form.Item name="image" label="镜像地址" rules={[{ required: true, message: '请输入镜像地址' }]}>
              <Input placeholder="选择镜像版本或手动输入地址" />
            </Form.Item>

            {/* v0.0.3: Template Selector */}
            <div className="grid grid-cols-2 gap-x-6">
              <Form.Item label="部署模板">
                <Select
                  placeholder="选择部署模板"
                  value={selectedTemplate}
                  onChange={handleTemplateChange}
                  allowClear
                >
                  {Object.entries(templatesByCategory).map(([category, tpls]) => (
                    <Select.OptGroup key={category} label={category}>
                      {tpls.map((t) => (
                        <Option key={t.name} value={t.name} title={t.metadata.description}>
                          {t.metadata.name}
                        </Option>
                      ))}
                    </Select.OptGroup>
                  ))}
                </Select>
              </Form.Item>

              <Form.Item label="服务类型">
                <Select
                  value={selectedServiceType}
                  onChange={setSelectedServiceType}
                  options={serviceTypeOptions}
                />
              </Form.Item>
            </div>

            <Form.Item name="gpus" label="GPU 选择">
              <Select
                mode="multiple"
                placeholder={selectedServerId ? '选择GPU' : '请先选择服务器'}
                disabled={!selectedServerId}
              >
                {gpuList.map((g) => (
                  <Option key={g.gpu} value={g.gpu} disabled={!g.free}>
                    GPU {g.gpu} - 已用 {g.used}MiB / {g.total}MiB {g.free ? '(空闲)' : '(占用)'}
                  </Option>
                ))}
              </Select>
            </Form.Item>

            <div className="grid grid-cols-2 gap-x-6">
              <Form.Item name="port" label="Port" rules={[{ required: true, message: '请输入端口号' }]}>
                <InputNumber min={10000} max={65535} style={{ width: '100%' }} placeholder="例: 34001" />
              </Form.Item>

              <Form.Item label="协议">
                <Select value={protocol} onChange={setProtocol}>
                  <Option value="http">HTTP</Option>
                  <Option value="https">HTTPS</Option>
                </Select>
              </Form.Item>
            </div>

            <Form.Item label="API Key (可选)">
              <Input.Password value={apiKey} onChange={(e) => setApiKey(e.target.value)} placeholder="输入 API Key 用于服务认证" />
            </Form.Item>

            {/* v0.0.6：监控页可见性，默认关闭（internal） */}
            <Form.Item
              name="monitor_visible"
              label="代码审计监控页"
              valuePropName="checked"
              initialValue={false}
              tooltip="开启后该服务展示在「代码审计」监控页（/code-audit）；内部开发/测试服务保持关闭"
            >
              <Switch checkedChildren="公开到监控页" unCheckedChildren="仅内部" />
            </Form.Item>

            {/* v0.0.3: Consul Config */}
            <div className="p-4 rounded-xl mb-4" style={{ background: 'var(--bg)' }}>
              <div className="flex items-center justify-between mb-3">
                <span className="text-sm font-medium" style={{ color: 'var(--text-secondary)' }}>Consul 注册</span>
                <Switch checked={allowConsul} onChange={setAllowConsul} />
              </div>
              {allowConsul && (
                <div className="space-y-3">
                  <div className="grid grid-cols-2 gap-x-4">
                    <div>
                      <label className="text-xs text-gray-500 mb-1 block">Consul Host</label>
                      <Input
                        value={consulHost}
                        onChange={(e) => setConsulHost(e.target.value)}
                        placeholder="consul.internal"
                      />
                    </div>
                    <div>
                      <label className="text-xs text-gray-500 mb-1 block">Consul Port</label>
                      <InputNumber
                        value={consulPort}
                        onChange={(v) => setConsulPort(v || 8500)}
                        style={{ width: '100%' }}
                        min={1}
                        max={65535}
                      />
                    </div>
                  </div>
                  <div className="flex items-center justify-between">
                    <label className="text-xs text-gray-500">自动检测 ACL Token</label>
                    <Switch
                      size="small"
                      checked={autoDetectAcl}
                      onChange={setAutoDetectAcl}
                    />
                  </div>
                  {autoDetectAcl && (
                    <Button
                      size="small"
                      loading={detectingAcl}
                      onClick={handleDetectConsulAcl}
                      className="w-full"
                    >
                      检测 Consul ACL Token
                    </Button>
                  )}
                </div>
              )}
            </div>

            <Form.Item>
              <div className="flex gap-3">
                <Button type="primary" onClick={handleDeploy} loading={deploying} className="!px-8">
                  部署
                </Button>
                <Button
                  onClick={() => {
                    const values = form.getFieldsValue();
                    quoteAgentFormDraft({
                      service_name: values.service_name,
                      server_id: values.server_id,
                      model_id: values.model_id,
                      image: values.image,
                      port: values.port,
                      gpus: values.gpus,
                      template_name: selectedTemplate,
                      service_type: selectedServiceType,
                      protocol,
                      visibility: values.monitor_visible ? 'public' : 'internal',
                      consul_host: consulHost,
                      consul_port: consulPort,
                      allow_consul: allowConsul,
                    });
                    message.success('已引用当前表单到智能体（不含密钥）');
                  }}
                >
                  引用当前表单
                </Button>
              </div>
            </Form.Item>
          </Form>
        </Card>
      </motion.div>

      {/* Recent Deployments Table */}
      <div>
        <div className="flex items-center justify-between mb-5">
          <div className="flex items-center gap-2.5">
            <Layers size={18} className="text-text-muted" />
            <h2 className="text-lg font-semibold" style={{ color: 'var(--text)' }}>
              最近部署
            </h2>
            <span className="text-xs px-2 py-0.5 rounded-full bg-primary/[0.08] text-primary font-medium">
              {deployments.length}
            </span>
          </div>
          <Button
            type="text"
            icon={<RefreshCw size={16} />}
            onClick={fetchData}
            loading={loading}
          >
            刷新
          </Button>
        </div>

        <div
          className="overflow-hidden"
          style={{
            borderRadius: '20px',
            background: 'var(--bg-card)',
            border: '1px solid var(--border)',
            boxShadow: '0 2px 12px rgba(0,0,0,0.04), 0 1px 3px rgba(0,0,0,0.03)',
          }}
        >
          <Table
            columns={columns}
            dataSource={deployments}
            rowKey="id"
            loading={loading}
            pagination={{ pageSize: 5 }}
            className="!border-0"
          />
        </div>
      </div>

      {/* Deploy Progress Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            {statusIcon(deployStatus)}
            <span>部署进度</span>
          </div>
        }
        open={progressModalOpen}
        onCancel={() => {
          stopProgressPolling();
          setProgressModalOpen(false);
        }}
        footer={null}
        width={560}
        closable={deployStatus === 'done' || deployStatus === 'failed'}
        maskClosable={false}
      >
        <div className="py-4">
          <Progress
            percent={deployProgress}
            strokeColor={deployStatus === 'failed' ? '#EF4444' : deployStatus === 'done' ? '#10B981' : '#5B8CFF'}
            status={deployStatus === 'done' ? 'success' : deployStatus === 'failed' ? 'exception' : 'active'}
            size={[500, 12]}
            className="!mb-6"
          />

          <div className="space-y-3">
            {Object.entries(deploySteps).filter(([key]) => key !== 'done' && key !== 'failed').map(([key, info]) => {
              const stepKey = deployStep;
              const stepKeys = Object.keys(deploySteps);
              // 未知步骤名（后端新增步骤）时 indexOf 返回 -1，回落到 0
              // 保证 pending 阶段高亮不整体失效
              const currentIndex = Math.max(stepKeys.indexOf(stepKey), 0);
              const thisIndex = stepKeys.indexOf(key);
              const isCompleted = currentIndex > thisIndex || (stepKey === key && (deployStatus === 'done'));
              const isCurrent = stepKey === key && deployStatus === 'running';
              const isPending = currentIndex < thisIndex;

              let stepColor = '#9CA3AF';
              let stepIcon = <div className="w-3.5 h-3.5 rounded-full border-2 border-current" />;

              if (isCompleted || (stepKey === 'done' && deployStatus === 'done')) {
                stepColor = '#10B981';
                stepIcon = <CheckCircle size={14} />;
              } else if (isCurrent) {
                stepColor = '#5B8CFF';
                stepIcon = <Loader2 size={14} className="animate-spin" />;
              } else if (stepKey === 'failed' && deployStatus === 'failed') {
                stepColor = '#EF4444';
                stepIcon = <AlertCircle size={14} />;
              }

              if (isPending && deployStatus !== 'pending') return null;

              return (
                <div
                  key={key}
                  className="flex items-center gap-3 px-3 py-2 rounded-xl"
                  style={{
                    background: isCurrent ? 'rgba(91,140,255,0.06)' : 'transparent',
                    color: stepColor,
                    fontWeight: isCurrent ? 500 : 400,
                  }}
                >
                  {stepIcon}
                  <span className="text-sm">{info.label}</span>
                  {isCurrent && deployMessage && (
                    <span className="text-xs" style={{ color: 'var(--text-secondary)', marginLeft: 'auto' }}>
                      {deployMessage}
                    </span>
                  )}
                  {isCompleted && (
                    <Tag color="green" className="ml-auto !m-0">完成</Tag>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </Modal>

      {/* YAML Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <FileText size={18} className="text-primary" />
            <span>部署配置</span>
          </div>
        }
        open={yamlModalOpen}
        onCancel={() => setYamlModalOpen(false)}
        footer={null}
        width={640}
      >
        <pre
          className="mt-4 p-4 rounded-xl overflow-auto"
          style={{
            background: 'var(--code-bg)',
            fontFamily: 'SF Mono, JetBrains Mono, Consolas, monospace',
            fontSize: '13px',
            lineHeight: '1.7',
            color: 'var(--code-text)',
            maxHeight: '500px',
          }}
        >
          {currentYaml}
        </pre>
      </Modal>

      {/* Log Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <Terminal size={18} className="text-primary" />
            <span>部署日志</span>
          </div>
        }
        open={logModalOpen}
        onCancel={handleCloseLogModal}
        footer={null}
        width={760}
      >
        <div
          className="mt-4 p-4 rounded-xl overflow-auto"
          style={{
            background: 'var(--code-bg)',
            fontFamily: 'SF Mono, JetBrains Mono, Consolas, monospace',
            fontSize: '13px',
            lineHeight: '1.7',
            maxHeight: '500px',
          }}
        >
          {logLines.map((line, i) => {
            const isError = line.includes('[ERROR]') || line.includes('[ALERT]') || line.includes('Error') || line.includes('error') || line.includes('Exception');
            return (
              <div key={i} style={{ color: isError ? '#F87171' : '#C9D1D9' }}>
                {line}
              </div>
            );
          })}
          <div ref={logEndRef} />
        </div>
      </Modal>

      {/* CURL Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <Code size={18} className="text-primary" />
            <span>CURL 命令</span>
          </div>
        }
        open={curlModalOpen}
        onCancel={() => { setCurlModalOpen(false); setCurlPayload(null); }}
        footer={[
          <Button key="copy" icon={<Copy size={14} />} onClick={async () => { if (await copyToClipboard(curlCommand)) message.success('已复制到剪贴板'); else message.error('复制失败，请手动选择复制'); }}>
            复制
          </Button>,
        ]}
        width={760}
      >
        <div className="mt-2 space-y-3">
          {curlPayload?.runtime?.external_access_note && (
            <Alert
              type="warning"
              showIcon
              message="端口与网络可达性（外网未必可访问）"
              description={curlPayload.runtime.external_access_note}
            />
          )}
          {!curlPayload?.runtime && (
            <Alert
              type="info"
              showIcon
              message="未从运行环境读取配置"
              description="Docker 容器不存在或未运行，且未能通过 kubectl 匹配到 Running Pod（需 SSH 节点已配置 kubectl 与集群权限）。以下为平台登记信息生成的示例 curl。"
            />
          )}
          <div className="flex flex-wrap gap-2 items-center">
            <Tag>
              {curlPayload?.meta_source === 'kubernetes'
                ? '来源: Kubernetes Pod'
                : curlPayload?.meta_source === 'container'
                  ? '来源: Docker 容器'
                  : '来源: 数据库'}
            </Tag>
            <Tag color={curlPayload?.protocol === 'https' ? 'orange' : 'blue'}>{curlPayload?.protocol?.toUpperCase() || 'HTTP'}</Tag>
            {curlPayload?.runtime?.host_network && <Tag color="geekblue">host 网络</Tag>}
            {curlPayload?.runtime?.port_mapped && <Tag color="purple">Docker 端口映射</Tag>}
            {curlPayload?.runtime?.k8s_pod && (
              <Tag color="magenta">
                K8s {(curlPayload.runtime.k8s_namespace || 'default')}/{curlPayload.runtime.k8s_pod}
                {curlPayload.runtime.k8s_container ? ` (${curlPayload.runtime.k8s_container})` : ''}
              </Tag>
            )}
            <Tag>{curlPayload?.access_host}:{curlPayload?.access_port}</Tag>
            {curlPayload?.model && <Tag color="cyan">模型: {curlPayload.model}</Tag>}
          </div>
        </div>
        <pre
          className="mt-4 p-4 rounded-xl overflow-auto"
          style={{
            background: 'var(--code-bg)',
            fontFamily: 'SF Mono, JetBrains Mono, Consolas, monospace',
            fontSize: '13px',
            lineHeight: '1.7',
            color: '#C9D1D9',
            maxHeight: '400px',
          }}
        >
          {curlCommand}
        </pre>
      </Modal>
    </motion.div>
  );
};

export default DeployFormPage;
