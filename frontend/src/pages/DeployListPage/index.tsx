import React, { useState, useEffect, useRef } from 'react';
import { motion } from 'framer-motion';
import { Table, Button, Space, Modal, message, Checkbox, Popover, Tag, Tooltip, Drawer, Descriptions, Badge, Alert, Select, Input, InputNumber, Form } from 'antd';
import { FileText, Trash2, Terminal, RefreshCw, Layers, Server as ServerIcon, Cpu, CheckCircle, XCircle, Loader2, Clock, ChevronDown, Activity, Code, Eye, Copy, Link2, KeyRound, EyeOff } from 'lucide-react';
import { getDeployments, scanSingleServer, deleteDeployment, getDeployYaml, getDeployLogsUrl, getServers, getDeploymentCurl, triggerHealthCheck, previewCloneDeployment, cloneDeployment, getConnectionCard, updateDeploymentApiKey, updateDeploymentVisibility } from '../../api';
import type { Server, Deployment, DeploymentCurlResponse } from '../../types';
import type { CloneDeployPreview, ConnectionCard } from '../../api';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { setAgentSelection } from '../../components/agent/useAgentPageContext';
import { isInteractiveTarget } from '../../components/agent/rowClick';
import { copyToClipboard } from '../../utils/clipboard';

const statusColorMap: Record<string, { bg: string; text: string }> = {
  running: { bg: 'rgba(16,185,129,0.1)', text: '#059669' },
  failed: { bg: 'rgba(239,68,68,0.1)', text: '#DC2626' },
  pending: { bg: 'rgba(245,158,11,0.1)', text: '#D97706' },
};

type HealthBadgeStatus = 'warning' | 'default' | 'success' | 'processing' | 'error';

const healthStatusColorMap: Record<string, { color: HealthBadgeStatus; text: string }> = {
  healthy: { color: 'success', text: '健康' },
  unhealthy: { color: 'error', text: '异常' },
  starting: { color: 'processing', text: '启动中' },
  timeout: { color: 'warning', text: '超时' },
  auth_failed: { color: 'error', text: '认证失败' },
  unknown: { color: 'default', text: '未检测' },
};

function badgeStatusForHealth(status: string | undefined, reachability?: string | null): HealthBadgeStatus {
  if (!status) return 'default';
  if (status === 'healthy' && reachability === 'internal') return 'warning';
  return healthStatusColorMap[status]?.color ?? 'default';
}

function healthStatusDisplayText(status: string | undefined, reachability?: string | null): string {
  if (!status) return '未检测';
  if (status === 'healthy' && reachability === 'internal') return '健康（仅内部可达）';
  return healthStatusColorMap[status]?.text ?? status;
}

type ServerScanStatus = 'idle' | 'scanning' | 'done' | 'error';

interface ScanProgress {
  serverId: number;
  serverName: string;
  status: ServerScanStatus;
  result?: { scanned: number; added: number; synced: number; skipped: number; removed: number; errors: string[] };
}

const DeployListPage: React.FC = () => {
  const [servers, setServers] = useState<Server[]>([]);
  const [deployments, setDeployments] = useState<Deployment[]>([]);
  const [loading, setLoading] = useState(false);
  const [yamlModalOpen, setYamlModalOpen] = useState(false);
  const [currentYaml, setCurrentYaml] = useState('');
  const [logModalOpen, setLogModalOpen] = useState(false);
  const [logLines, setLogLines] = useState<string[]>([]);
  const [filterServerId, setFilterServerId] = useState<number | undefined>(undefined);
  // 当前选中行（供智能体上下文回显/行高亮共用一份状态）
  const selectedDeploymentId = useAgentPanelStore(
    (state) => (state.pageContext.selected_ids?.deployment_id as number | undefined) ?? null,
  );
  const [filterModelName, setFilterModelName] = useState<string>('');
  const [scanProgress, setScanProgress] = useState<ScanProgress[]>([]);
  const [scanPopoverOpen, setScanPopoverOpen] = useState(false);
  const [selectedServerIds, setSelectedServerIds] = useState<number[]>([]);
  const [scanMode, setScanMode] = useState<'quick' | 'scan'>('quick');
  const [lastScanTime, setLastScanTime] = useState<string>('');
  const logEventSource = useRef<EventSource | null>(null);
  const logEndRef = useRef<HTMLDivElement | null>(null);

  // v0.0.3 new state
  const [detailDrawerOpen, setDetailDrawerOpen] = useState(false);
  const [selectedDeploy, setSelectedDeploy] = useState<Deployment | null>(null);
  const [curlModalOpen, setCurlModalOpen] = useState(false);
  const [curlCommand, setCurlCommand] = useState('');
  const [curlPayload, setCurlPayload] = useState<DeploymentCurlResponse | null>(null);
  const [checkingHealth, setCheckingHealth] = useState<Record<number, boolean>>({});
  // R1 连接信息卡
  const [connCardOpen, setConnCardOpen] = useState(false);
  const [connCardDeployId, setConnCardDeployId] = useState<number>(0);
  const [connCard, setConnCard] = useState<ConnectionCard | null>(null);
  const [connCardSaving, setConnCardSaving] = useState(false);
  const [apiKeyInput, setApiKeyInput] = useState('');

  useEffect(() => {
    if (logEndRef.current) {
      logEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [logLines]);

  useEffect(() => {
    fetchData();
  }, []);

  // 日志 SSE 在组件卸载（切路由）时必须关闭：后端是 SSH docker logs --follow
  // (timeout=600s)，不关会挂 10 分钟占住 SSH 连接
  useEffect(() => {
    return () => {
      logEventSource.current?.close();
      logEventSource.current = null;
    };
  }, []);

  const fetchData = async () => {
    setLoading(true);
    try {
      const [serverRes, deployRes] = await Promise.all([
        getServers(),
        getDeployments(),
      ]);
      setServers(serverRes.data);
      setDeployments(deployRes.data);
    } catch (e) {
      message.error('获取数据失败');
    } finally {
      setLoading(false);
    }
  };

  const modelNames = Array.from(
    new Set(
      deployments
        .map((d) => d.model_name || d.detected_model_name)
        .filter(Boolean),
    ),
  );

  const filteredDeployments = deployments.filter((d) => {
    if (filterServerId !== undefined && d.server_id !== filterServerId) return false;
    if (filterModelName) {
      const dModel = d.model_name || d.detected_model_name || '';
      if (!dModel.toLowerCase().includes(filterModelName.toLowerCase())) return false;
    }
    return true;
  });

  const handleQuickRefresh = async () => {
    setLoading(true);
    try {
      const [serverRes, deployRes] = await Promise.all([
        getServers(),
        getDeployments(),
      ]);
      setServers(serverRes.data);
      setDeployments(deployRes.data);
      const now = new Date();
      setLastScanTime(now.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }));
      message.success('刷新成功');
    } catch (e) {
      message.error('刷新失败');
    } finally {
      setLoading(false);
    }
  };

  // 组件卸载标记：逐台扫描可达数十秒，期间切页后所有 setState 都是无效应跳过
  const scanAbortedRef = useRef(false);
  useEffect(() => {
    scanAbortedRef.current = false;
    return () => {
      scanAbortedRef.current = true;
    };
  }, []);

  const handleProgressiveScan = async () => {
    if (selectedServerIds.length === 0) {
      message.warning('请至少选择一台服务器');
      return;
    }

    setLoading(true);
    setScanPopoverOpen(false);

    const progress: ScanProgress[] = selectedServerIds.map((sid) => {
      const srv = servers.find((s) => s.id === sid);
      return { serverId: sid, serverName: srv?.name || `Server ${sid}`, status: 'idle' };
    });
    setScanProgress(progress);

    let totalScanned = 0;
    let totalAdded = 0;
    let totalSynced = 0;

    for (let i = 0; i < progress.length; i++) {
      if (scanAbortedRef.current) return; // 已切页，停止后续扫描
      setScanProgress((prev) => prev.map((p, idx) => idx === i ? { ...p, status: 'scanning' } : p));

      try {
        const res = await scanSingleServer(progress[i].serverId);
        const result = res.data;

        setScanProgress((prev) => prev.map((p, idx) => idx === i ? {
          ...p,
          status: 'done',
          result,
        } : p));

        totalScanned += result.scanned || 0;
        totalAdded += result.added || 0;
        totalSynced += result.synced || 0;

        const deployRes = await getDeployments();
        setDeployments(deployRes.data);
      } catch (e) {
        setScanProgress((prev) => prev.map((p, idx) => idx === i ? { ...p, status: 'error' } : p));
      }
    }
    if (scanAbortedRef.current) return;

    const now = new Date();
    setLastScanTime(now.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }));
    message.success(`扫描完成: 扫描${totalScanned}个, 新增${totalAdded}个, 同步${totalSynced}个`);
    setLoading(false);

    // 5 秒后清进度（保留勾选，用户扫第二批不必重选）
    setTimeout(() => {
      if (scanAbortedRef.current) return;
      setScanProgress([]);
    }, 5000);
  };

  const handleToggleServerSelection = (serverId: number) => {
    setSelectedServerIds((prev) =>
      prev.includes(serverId)
        ? prev.filter((id) => id !== serverId)
        : [...prev, serverId]
    );
  };

  const handleSelectAllServers = () => {
    if (selectedServerIds.length === servers.length) {
      setSelectedServerIds([]);
    } else {
      setSelectedServerIds(servers.map((s) => s.id));
    }
  };

  const handleDelete = (id: number) => {
    // 删除不可逆（docker rm -f + 记录删除 + 自动落库方案），必须二次确认
    Modal.confirm({
      title: '确认删除部署？',
      content: '将执行 docker rm -f 删除容器并移除平台记录（部署方式会自动保存为方案）。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        try {
          await deleteDeployment(id);
          message.success('删除成功');
          fetchData();
        } catch (e) {
          message.error('删除失败');
        }
      },
    });
  };

  // ====== 克隆部署 ======
  const [cloneOpen, setCloneOpen] = useState(false);
  const [cloneSource, setCloneSource] = useState<Deployment | null>(null);
  const [cloneLoading, setCloneLoading] = useState(false);
  const [cloneSubmitting, setCloneSubmitting] = useState(false);
  const [clonePreview, setClonePreview] = useState<CloneDeployPreview | null>(null);
  const [cloneForm] = Form.useForm();
  const clonePreviewSeq = useRef(0);

  const handleOpenClone = (record: Deployment) => {
    setCloneSource(record);
    setClonePreview(null);
    cloneForm.resetFields();
    // 默认选第一台与源不同的服务器
    const other = servers.find((s) => s.id !== record.server_id) || servers[0];
    if (other) {
      cloneForm.setFieldsValue({ target_server_id: other.id, service_name: '', gpus: '', port: undefined });
      handlePreviewClone(record.id, other.id);
    }
    setCloneOpen(true);
  };

  const handlePreviewClone = async (deploymentId: number, targetServerId: number) => {
    // 请求序号守卫：慢响应晚到不能覆盖新请求的结果；卸载后不再 setState
    const seq = ++clonePreviewSeq.current;
    setCloneLoading(true);
    try {
      const values = cloneForm.getFieldsValue();
      const res = await previewCloneDeployment(deploymentId, {
        target_server_id: targetServerId,
        service_name: values.service_name || undefined,
        gpus: values.gpus || undefined,
        port: values.port ?? undefined,
      });
      if (seq !== clonePreviewSeq.current || scanAbortedRef.current) return;
      setClonePreview(res.data);
    } catch (e: any) {
      if (seq !== clonePreviewSeq.current || scanAbortedRef.current) return;
      const detail = e?.response?.data?.detail || '克隆参数组装失败';
      message.error(String(detail));
      setClonePreview(null);
    } finally {
      if (seq === clonePreviewSeq.current) setCloneLoading(false);
    }
  };

  const handleSubmitClone = async () => {
    if (!cloneSource || !clonePreview) return;
    setCloneSubmitting(true);
    try {
      const values = cloneForm.getFieldsValue();
      await cloneDeployment(cloneSource.id, {
        target_server_id: values.target_server_id,
        service_name: clonePreview.service_name,
        gpus: clonePreview.gpus,
        port: clonePreview.port,
      });
      message.success(`克隆部署已启动: ${clonePreview.service_name}`);
      setCloneOpen(false);
      fetchData();
      // 接口返回时后台线程还没写完状态，立刻刷新会停在 pending
      window.setTimeout(() => { if (!scanAbortedRef.current) fetchData(); }, 2000);
      window.setTimeout(() => { if (!scanAbortedRef.current) fetchData(); }, 8000);
    } catch (e: any) {
      const detail = e?.response?.data?.detail || '克隆部署失败';
      message.error(String(detail));
    } finally {
      setCloneSubmitting(false);
    }
  };

  const cloneDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const handleCloneFormChange = () => {
    // 300ms 防抖：每个键入字符都触发一次 preview 请求会打爆后端（组装含 DB 查询）
    if (cloneDebounceRef.current) clearTimeout(cloneDebounceRef.current);
    cloneDebounceRef.current = setTimeout(() => {
      const values = cloneForm.getFieldsValue();
      if (values.target_server_id && cloneSource) {
        handlePreviewClone(cloneSource.id, values.target_server_id);
      }
    }, 300);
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

  // v0.0.3 new handlers
  const handleShowDetail = (record: Deployment) => {
    setSelectedDeploy(record);
    setDetailDrawerOpen(true);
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

  // R1 连接信息卡
  const handleShowConnCard = async (id: number) => {
    try {
      const res = await getConnectionCard(id);
      setConnCard(res.data);
      setConnCardDeployId(id);
      setApiKeyInput('');
      setConnCardOpen(true);
    } catch (e) {
      message.error('获取连接信息失败');
    }
  };

  const handleSaveApiKey = async (id: number) => {
    setConnCardSaving(true);
    try {
      await updateDeploymentApiKey(id, apiKeyInput.trim());
      message.success('api_key 已更新（运行中容器需重启后按新 key 鉴权）');
      const res = await getConnectionCard(id);
      setConnCard(res.data);
      setApiKeyInput('');
    } catch (e: any) {
      message.error(`更新失败: ${e?.response?.data?.detail || '未知错误'}`);
    } finally {
      setConnCardSaving(false);
    }
  };

  const handleHealthCheck = async (id: number) => {
    setCheckingHealth(prev => ({ ...prev, [id]: true }));
    try {
      const res = await triggerHealthCheck(id);
      const hc = res.data.health_check;
      const status = hc?.status;
      const reach = hc?.reachability;
      const label =
        status === 'healthy' && reach === 'internal'
          ? '健康（仅内部可达）'
          : (healthStatusColorMap as Record<string, { text: string }>)[status]?.text || status;
      if (status === 'healthy') {
        if (reach === 'internal') {
          message.warning(hc?.error || '健康（仅节点内可达），平台到外部的访问路径不通或未放行');
        } else {
          message.success('服务健康检查通过');
        }
      } else {
        message.warning(`服务状态: ${label}`);
      }
      fetchData();
    } catch (e: any) {
      message.error(`健康检查失败: ${e.response?.data?.detail || '未知错误'}`);
    } finally {
      setCheckingHealth(prev => ({ ...prev, [id]: false }));
    }
  };

  const columns = [
    {
      title: '服务名',
      dataIndex: 'service_name',
      key: 'service_name',
      render: (text: string, record: Deployment) => (
        <span
          className="font-medium cursor-pointer hover:text-primary"
          style={{ color: 'var(--text)' }}
          onClick={() => handleShowDetail(record)}
        >
          {text}
        </span>
      ),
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
      title: '模型名',
      dataIndex: 'model_name',
      key: 'model_name',
      render: (text: string, record: Deployment) => {
        const label = text || record.detected_model_name || '-';
        return (
          <span className="flex items-center gap-1.5" style={{ color: 'var(--text-secondary)' }}>
            {label}
          </span>
        );
      },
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
        return <Tag color={colors[type] || 'default'}>{type || 'chat'}</Tag>;
      },
    },
    {
      title: '健康状态',
      dataIndex: 'health_status',
      key: 'health_status',
      render: (_: unknown, record: Deployment) => {
        const status = record.health_status;
        const reach = record.health_reachability;
        return (
          <Badge status={badgeStatusForHealth(status, reach)} text={healthStatusDisplayText(status, reach)} />
        );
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
    {
      title: '监控页',
      dataIndex: 'visibility',
      key: 'visibility',
      width: 96,
      render: (visibility: string | undefined, record: Deployment) => {
        const isPublic = visibility === 'public';
        return (
          <Tooltip title={isPublic ? '展示在 /code-audit 监控页，点击改为内部（隐藏）' : '内部服务，不出现在监控页，点击改为公开'}>
            <Tag
              color={isPublic ? 'green' : 'default'}
              style={{ cursor: 'pointer' }}
              onClick={async () => {
                try {
                  await updateDeploymentVisibility(record.id, isPublic ? 'internal' : 'public');
                  message.success(isPublic ? '已改为内部（监控页不再展示）' : '已公开到监控页');
                  fetchData();
                } catch (e: any) {
                  message.error(`切换失败: ${e?.response?.data?.detail || '未知错误'}`);
                }
              }}
            >
              {isPublic ? <Eye size={11} style={{ marginRight: 3, verticalAlign: -1 }} /> : <EyeOff size={11} style={{ marginRight: 3, verticalAlign: -1 }} />}
              {isPublic ? '公开' : '内部'}
            </Tag>
          </Tooltip>
        );
      },
    },
    { title: 'Port', dataIndex: 'port', key: 'port' },
    {
      title: '操作',
      key: 'action',
      width: 310,
      render: (_: any, record: Deployment) => (
        <Space size={4}>
          <Tooltip title="详情">
            <Button type="text" size="small" icon={<Eye size={14} />} onClick={() => handleShowDetail(record)} />
          </Tooltip>
          <Tooltip title="配置">
            <Button type="text" size="small" icon={<FileText size={14} />} onClick={() => handleViewYaml(record.id)} />
          </Tooltip>
          <Tooltip title="日志">
            <Button type="text" size="small" icon={<Terminal size={14} />} onClick={() => handleViewLogs(record.id)} />
          </Tooltip>
          <Tooltip title="健康检查">
            <Button type="text" size="small" icon={<Activity size={14} />} onClick={() => handleHealthCheck(record.id)} loading={checkingHealth[record.id]} />
          </Tooltip>
          <Tooltip title="CURL">
            <Button type="text" size="small" icon={<Code size={14} />} onClick={() => handleShowCurl(record.id)} />
          </Tooltip>
          <Tooltip title="连接信息">
            <Button type="text" size="small" icon={<Link2 size={14} />} onClick={() => handleShowConnCard(record.id)} />
          </Tooltip>
          <Tooltip title="克隆部署到其他服务器/显卡">
            <Button type="text" size="small" icon={<Copy size={14} />} onClick={() => handleOpenClone(record)} />
          </Tooltip>
          <Tooltip title="删除">
            <Button type="text" size="small" danger icon={<Trash2 size={14} />} onClick={() => handleDelete(record.id)} />
          </Tooltip>
        </Space>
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
            <Layers size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>
              部署列表
            </h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              查看和管理所有部署实例
            </p>
          </div>
        </div>
      </div>

      <div className="flex items-center justify-between mb-5">
        <div className="flex items-center gap-2.5">
          <Layers size={18} className="text-text-muted" />
          <span className="text-xs px-2 py-0.5 rounded-full bg-primary/[0.08] text-primary font-medium">
            {filteredDeployments.length} / {deployments.length}
          </span>
          {lastScanTime && (
            <span className="flex items-center gap-1 text-xs" style={{ color: 'var(--text-secondary)' }}>
              <Clock size={12} />
              最后更新 {lastScanTime}
            </span>
          )}
        </div>
        <div className="flex items-center gap-3">
          <select
            className="px-3 py-1.5 rounded-lg text-sm border"
            style={{
              background: 'var(--bg-card)',
              borderColor: 'var(--border)',
              color: 'var(--text-secondary)',
              minWidth: 160,
            }}
            value={filterServerId !== undefined ? filterServerId : ''}
            onChange={(e) => setFilterServerId(e.target.value ? Number(e.target.value) : undefined)}
          >
            <option value="">全部服务器</option>
            {servers.map((s) => (
              <option key={s.id} value={s.id}>{s.name}</option>
            ))}
          </select>
          <select
            className="px-3 py-1.5 rounded-lg text-sm border"
            style={{
              background: 'var(--bg-card)',
              borderColor: 'var(--border)',
              color: 'var(--text-secondary)',
              minWidth: 180,
            }}
            value={filterModelName}
            onChange={(e) => setFilterModelName(e.target.value)}
          >
            <option value="">全部模型</option>
            {modelNames.map((n) => (
              <option key={n} value={n}>{n}</option>
            ))}
          </select>

          <div className="flex items-center rounded-lg border overflow-hidden" style={{ borderColor: 'var(--border)' }}>
            <button
              className={`px-3 py-1.5 text-xs font-medium transition-colors ${scanMode === 'quick' ? 'bg-primary text-white' : 'bg-transparent'}`}
              style={{ color: scanMode === 'quick' ? '#fff' : 'var(--text-secondary)' }}
              onClick={() => setScanMode('quick')}
            >
              快速
            </button>
            <button
              className={`px-3 py-1.5 text-xs font-medium transition-colors ${scanMode === 'scan' ? 'bg-primary text-white' : 'bg-transparent'}`}
              style={{ color: scanMode === 'scan' ? '#fff' : 'var(--text-secondary)' }}
              onClick={() => setScanMode('scan')}
            >
              扫描
            </button>
          </div>

          {scanMode === 'scan' && (
            <Popover
              open={scanPopoverOpen}
              onOpenChange={setScanPopoverOpen}
              trigger="click"
              placement="bottomRight"
              title={
                <div className="flex items-center justify-between">
                  <span className="font-medium text-sm">选择要扫描的服务器</span>
                  <Button type="link" size="small" onClick={handleSelectAllServers}>
                    {selectedServerIds.length === servers.length ? '取消全选' : '全选'}
                  </Button>
                </div>
              }
              content={
                <div className="min-w-[200px]">
                  <div className="space-y-1">
                    {servers.map((s) => {
                      const progress = scanProgress.find((p) => p.serverId === s.id);
                      return (
                        <label
                          key={s.id}
                          className="flex items-center gap-2 px-2 py-1.5 rounded hover:bg-[var(--hover)] cursor-pointer"
                          style={{ color: progress?.status === 'scanning' ? '#3B82F6' : progress?.status === 'done' ? '#10B981' : progress?.status === 'error' ? '#EF4444' : 'var(--text-secondary)' }}
                        >
                          <Checkbox
                            checked={selectedServerIds.includes(s.id)}
                            onChange={() => handleToggleServerSelection(s.id)}
                          />
                          {progress?.status === 'scanning' && <Loader2 size={14} className="animate-spin" />}
                          {progress?.status === 'done' && <CheckCircle size={14} />}
                          {progress?.status === 'error' && <XCircle size={14} />}
                          <span className="text-sm">{s.name}</span>
                          {progress?.result && (
                            <span className="text-xs ml-auto" style={{ color: 'var(--text-secondary)' }}>
                              {progress.result.added > 0 && `+${progress.result.added}`}
                              {progress.result.synced > 0 && ` · ${progress.result.synced}`}
                            </span>
                          )}
                        </label>
                      );
                    })}
                  </div>
                  <div className="mt-3 pt-2 border-t" style={{ borderColor: 'var(--border)' }}>
                    <Button
                      type="primary"
                      size="small"
                      block
                      loading={loading}
                      disabled={selectedServerIds.length === 0}
                      onClick={handleProgressiveScan}
                    >
                      开始扫描 ({selectedServerIds.length})
                    </Button>
                  </div>
                </div>
              }
            >
              <Button
                type="text"
                icon={<ChevronDown size={14} />}
                loading={loading}
                disabled={scanProgress.some((p) => p.status === 'scanning')}
              >
                选择服务器
              </Button>
            </Popover>
          )}

          {scanMode === 'quick' && (
            <Button
              type="text"
              icon={<RefreshCw size={16} />}
              onClick={handleQuickRefresh}
              loading={loading}
            >
              刷新
            </Button>
          )}
        </div>
      </div>

      {scanProgress.length > 0 && (
        <div className="mb-4 px-4 py-3 rounded-xl border" style={{ background: 'var(--bg-card)', borderColor: 'var(--border)' }}>
          <div className="flex items-center gap-2 mb-2">
            <Loader2 size={14} className={scanProgress.some((p) => p.status === 'scanning') ? 'animate-spin text-blue-500' : 'text-gray-400'} />
            <span className="text-sm font-medium" style={{ color: 'var(--text-secondary)' }}>
              扫描进度
            </span>
            <span className="text-xs ml-auto" style={{ color: 'var(--text-secondary)' }}>
              {scanProgress.filter((p) => p.status === 'done').length}/{scanProgress.length} 已完成
            </span>
          </div>
          <div className="flex items-center gap-2 flex-wrap">
            {scanProgress.map((p) => (
              <span
                key={p.serverId}
                className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-xs font-medium"
                style={{
                  background: p.status === 'scanning' ? 'rgba(59,130,246,0.1)' : p.status === 'done' ? 'rgba(16,185,129,0.1)' : p.status === 'error' ? 'rgba(239,68,68,0.1)' : 'rgba(107,114,128,0.1)',
                  color: p.status === 'scanning' ? '#3B82F6' : p.status === 'done' ? '#059669' : p.status === 'error' ? '#DC2626' : '#6B7280',
                }}
              >
                {p.status === 'scanning' && <Loader2 size={12} className="animate-spin" />}
                {p.status === 'done' && <CheckCircle size={12} />}
                {p.status === 'error' && <XCircle size={12} />}
                {p.serverName}
                {p.result && p.result.added > 0 && (
                  <span className="ml-1">(+{p.result.added})</span>
                )}
              </span>
            ))}
          </div>
        </div>
      )}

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
          dataSource={filteredDeployments}
          rowKey="id"
          loading={loading}
          pagination={false}
          className="!border-0"
          rowClassName={(record) => (record.id === selectedDeploymentId ? 'agent-selected-row' : '')}
          onRow={(record) => ({
            onClick: (e) => {
              if (isInteractiveTarget(e.target)) return;
              setAgentSelection(
                { deployment_id: record.id, server_id: record.server_id, model_id: record.model_id },
                { status: record.status, service_name: record.service_name },
                `部署 ${record.service_name}（#${record.id}）`,
              );
            },
          })}
        />
      </div>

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

      {/* Clone Deployment Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <Copy size={18} className="text-blue-500" />
            <span>克隆部署{cloneSource ? `：${cloneSource.service_name}` : ''}</span>
          </div>
        }
        open={cloneOpen}
        onCancel={() => setCloneOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setCloneOpen(false)}>取消</Button>,
          <Button
            key="submit"
            type="primary"
            loading={cloneSubmitting}
            disabled={!clonePreview}
            onClick={handleSubmitClone}
          >
            开始克隆部署
          </Button>,
        ]}
        width={560}
      >
        <Form
          form={cloneForm}
          layout="vertical"
          onValuesChange={handleCloneFormChange}
          className="mt-4"
        >
          <Form.Item
            name="target_server_id"
            label="目标服务器"
            rules={[{ required: true, message: '请选择目标服务器' }]}
          >
            <Select
              placeholder="选择目标服务器"
              options={servers.map((s) => ({
                value: s.id,
                label: `${s.name} (${s.ip})`,
              }))}
            />
          </Form.Item>
          <div className="grid grid-cols-3 gap-3">
            <Form.Item name="service_name" label="新服务名" tooltip="留空 = 自动 <源名>-clone">
              <Input placeholder="留空自动生成" allowClear />
            </Form.Item>
            <Form.Item name="gpus" label="GPU" tooltip="留空 = 自动选 N 张空闲（N = 源 GPU 数）">
              <Input placeholder="如 0,1" allowClear />
            </Form.Item>
            <Form.Item name="port" label="端口" tooltip="留空 = 复用源端口，占用则 +1">
              <InputNumber placeholder="自动" style={{ width: '100%' }} min={1} max={65535} />
            </Form.Item>
          </div>
        </Form>

        {cloneLoading && (
          <div className="mt-2 text-gray-500 text-sm flex items-center gap-2">
            <Loader2 size={14} className="animate-spin" />
            正在组装克隆参数（探测空闲 GPU / 端口）...
          </div>
        )}

        {clonePreview && (
          <div className="mt-4 p-3 rounded-xl bg-blue-50/60 text-sm space-y-1.5">
            <div className="font-medium text-blue-700 mb-2">克隆参数预览</div>
            <div><span className="text-gray-500">服务名：</span>{clonePreview.service_name}</div>
            <div><span className="text-gray-500">镜像：</span><code className="text-xs">{clonePreview.image}</code></div>
            <div><span className="text-gray-500">GPU：</span>{clonePreview.gpus}</div>
            <div><span className="text-gray-500">端口：</span>{clonePreview.port}</div>
            {clonePreview._target_model_missing && (
              <Alert
                className="mt-2"
                type="warning"
                showIcon
                message="目标服务器未登记该模型"
                description="部署时若远端路径不存在，会自动从模型库路径 rsync 同步到 /opt/models/<模型名>（首次部署可能耗时较长）。"
              />
            )}
          </div>
        )}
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
          <Button key="copy" onClick={async () => { if (await copyToClipboard(curlCommand)) message.success('已复制到剪贴板'); else message.error('复制失败，请手动选择复制'); }}>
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

      {/* Connection Card Modal (R1) */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <Link2 size={18} className="text-primary" />
            <span>连接信息</span>
          </div>
        }
        open={connCardOpen}
        onCancel={() => { setConnCardOpen(false); setConnCard(null); }}
        footer={null}
        width={560}
      >
        {connCard && (
          <div className="mt-2 space-y-4">
            <Descriptions title="第三方接入" column={1} size="small" bordered>
              <Descriptions.Item label="Base URL">
                <span className="flex items-center gap-2">
                  <code className="text-xs">{connCard.base_url}</code>
                  <Button
                    type="link"
                    size="small"
                    icon={<Copy size={12} />}
                    onClick={async () => {
                      if (await copyToClipboard(`export OPENAI_BASE_URL=${connCard.base_url}`)) {
                        message.success('已复制 OPENAI_BASE_URL');
                      }
                    }}
                  />
                </span>
              </Descriptions.Item>
              <Descriptions.Item label="模型名">
                <span className="flex items-center gap-2">
                  <code className="text-xs">{connCard.model_name || '-'}</code>
                  <Button
                    type="link"
                    size="small"
                    icon={<Copy size={12} />}
                    onClick={async () => {
                      if (await copyToClipboard(connCard.model_name || '')) {
                        message.success('已复制模型名');
                      }
                    }}
                  />
                </span>
              </Descriptions.Item>
              <Descriptions.Item label="API Key">
                <span className="flex items-center gap-2">
                  <KeyRound size={13} className={connCard.has_api_key ? 'text-amber-500' : 'text-gray-400'} />
                  {connCard.has_api_key ? connCard.api_key_masked : '未设置'}
                  <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>{connCard.api_key_hint}</span>
                </span>
              </Descriptions.Item>
              <Descriptions.Item label="类型 / 协议">
                <Tag>{connCard.service_type || 'chat'}</Tag>
                <Tag color={connCard.protocol === 'https' ? 'orange' : 'blue'}>{connCard.protocol?.toUpperCase()}</Tag>
              </Descriptions.Item>
            </Descriptions>

            <div className="text-xs p-3 rounded-lg" style={{ background: 'var(--bg-card)', color: 'var(--text-secondary)' }}>
              OpenAI 兼容调用：<code>base_url={connCard.base_url}</code>，<code>model={connCard.model_name}</code>
              {connCard.has_api_key ? '，请求头带 Authorization: Bearer &lt;key&gt;' : '（内网无需鉴权）'}
            </div>

            <div>
              <div className="text-sm font-medium mb-2">补填 / 轮换 API Key</div>
              <Space.Compact style={{ width: '100%' }}>
                <Input
                  placeholder={connCard.has_api_key ? '输入新 key（留空提交 = 清除）' : '输入 api_key（内网可留空）'}
                  value={apiKeyInput}
                  onChange={(e) => setApiKeyInput(e.target.value)}
                />
                <Button
                  type="primary"
                  loading={connCardSaving}
                  disabled={!connCard.has_api_key && !apiKeyInput.trim()}
                  onClick={() => handleSaveApiKey(connCardDeployId)}
                >
                  保存
                </Button>
              </Space.Compact>
              <div className="text-xs mt-1" style={{ color: 'var(--text-secondary)' }}>
                库内值立即生效；运行中容器需重启后才按新 key 鉴权。
              </div>
            </div>
          </div>
        )}
      </Modal>

      {/* Service Detail Drawer */}
      <Drawer
        title={
          <div className="flex items-center gap-2">
            <ServerIcon size={18} className="text-primary" />
            <span>{selectedDeploy?.service_name}</span>
          </div>
        }
        placement="right"
        width={600}
        onClose={() => setDetailDrawerOpen(false)}
        open={detailDrawerOpen}
      >
        {selectedDeploy && (
          <div className="space-y-6">
            {/* Status Section */}
            <div className="flex items-center gap-4">
              <Badge
                status={selectedDeploy.status === 'running' ? 'success' : selectedDeploy.status === 'failed' ? 'error' : 'processing'}
                text={selectedDeploy.status}
              />
              {selectedDeploy.health_status && (
                <Badge
                  status={badgeStatusForHealth(selectedDeploy.health_status, selectedDeploy.health_reachability)}
                  text={`健康: ${healthStatusDisplayText(selectedDeploy.health_status, selectedDeploy.health_reachability)}`}
                />
              )}
            </div>

            {/* Basic Info */}
            <Descriptions title="基本信息" column={2} size="small" bordered>
              <Descriptions.Item label="服务名">{selectedDeploy.service_name}</Descriptions.Item>
              <Descriptions.Item label="服务器">
                {servers.find(s => s.id === selectedDeploy.server_id)?.name || selectedDeploy.server_id}
              </Descriptions.Item>
              <Descriptions.Item label="模型">{selectedDeploy.model_name || selectedDeploy.detected_model_name}</Descriptions.Item>
              <Descriptions.Item label="镜像">{selectedDeploy.image}</Descriptions.Item>
              <Descriptions.Item label="GPU">{selectedDeploy.gpus}</Descriptions.Item>
              <Descriptions.Item label="端口">{selectedDeploy.port}</Descriptions.Item>
              <Descriptions.Item label="类型">
                <Tag>{selectedDeploy.service_type || 'chat'}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="协议">{selectedDeploy.protocol || 'http'}</Descriptions.Item>
            </Descriptions>

            {/* Template Info */}
            {selectedDeploy.template_name && (
              <Descriptions title="模板信息" column={1} size="small" bordered>
                <Descriptions.Item label="模板名称">{selectedDeploy.template_name}</Descriptions.Item>
              </Descriptions>
            )}

            {/* Health Check */}
            {selectedDeploy.health_url && (
              <Descriptions title="健康检查" column={1} size="small" bordered>
                <Descriptions.Item label="检测端点">
                  <code className="text-xs">{selectedDeploy.health_url}</code>
                </Descriptions.Item>
                <Descriptions.Item label="状态">
                  <Badge
                    status={badgeStatusForHealth(selectedDeploy.health_status, selectedDeploy.health_reachability)}
                    text={healthStatusDisplayText(selectedDeploy.health_status, selectedDeploy.health_reachability)}
                  />
                </Descriptions.Item>
              </Descriptions>
            )}

            {/* Consul Info */}
            {selectedDeploy.consul_token_source && (
              <Descriptions title="Consul" column={1} size="small" bordered>
                <Descriptions.Item label="Token 来源">{selectedDeploy.consul_token_source}</Descriptions.Item>
              </Descriptions>
            )}

            {/* Created */}
            <div className="text-xs" style={{ color: 'var(--text-secondary)' }}>
              创建时间: {new Date(selectedDeploy.created_at).toLocaleString('zh-CN')}
            </div>
          </div>
        )}
      </Drawer>
    </motion.div>
  );
};

export default DeployListPage;
