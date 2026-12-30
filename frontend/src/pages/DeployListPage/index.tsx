import React, { useState, useEffect, useRef, useMemo } from 'react';
import { motion } from 'framer-motion';
import { Table, Button, Space, Modal, message, Checkbox, Popover, Tag, Tooltip, Drawer, Descriptions, Badge, Alert, Select, Input, InputNumber, Form, Dropdown } from 'antd';
import { FileText, Trash2, Terminal, RefreshCw, Layers, Server as ServerIcon, Cpu, CheckCircle, XCircle, Loader2, Clock, ChevronDown, Activity, Code, Eye, Copy, Link2, KeyRound, EyeOff, Square, Play, RotateCw, MoreHorizontal, AlertTriangle, Globe } from 'lucide-react';
import { getDeployments, scanSingleServer, deleteDeployment, getDeployYaml, getServers, getDeploymentCurl, triggerHealthCheck, previewCloneDeployment, cloneDeployment, getConnectionCard, updateDeploymentApiKey, updateDeploymentVisibility, controlDeploymentLifecycle, batchDeleteDeployments } from '../../api';
import type { Server, Deployment, DeploymentCurlResponse } from '../../types';
import type { CloneDeployPreview, ConnectionCard } from '../../api';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { setAgentSelection } from '../../components/agent/useAgentPageContext';
import { isInteractiveTarget } from '../../components/agent/rowClick';
import { copyToClipboard } from '../../utils/clipboard';
import { useDeployEvents } from '../../hooks/useDeployEvents';
import DeploymentLogModal from '../../components/DeploymentLogModal';

const statusColorMap: Record<string, { bg: string; text: string }> = {
  running: { bg: 'rgba(16,185,129,0.1)', text: '#059669' },
  failed: { bg: 'rgba(239,68,68,0.1)', text: '#DC2626' },
  pending: { bg: 'rgba(245,158,11,0.1)', text: '#D97706' },
  starting: { bg: 'rgba(245,158,11,0.1)', text: '#D97706' },
  stopped: { bg: 'rgba(107,114,128,0.12)', text: '#6B7280' },
};

// 容器状态汉化（列表主徽标）
const statusTextMap: Record<string, string> = {
  running: '运行中',
  failed: '失败',
  pending: '部署中',
  starting: '启动中',
  stopped: '已停止',
};

function statusDisplayText(status: string): string {
  return statusTextMap[status] ?? status;
}

// 相对时间：3 天内展示「x 小时前」，更早展示「x 天前」；tooltip 由调用方给绝对时间
function relativeTime(iso: string): string {
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return '—';
  const diffMs = Date.now() - t;
  const diffMin = Math.floor(diffMs / 60000);
  if (diffMin < 1) return '刚刚';
  if (diffMin < 60) return `${diffMin} 分钟前`;
  const diffHour = Math.floor(diffMin / 60);
  if (diffHour < 24) return `${diffHour} 小时前`;
  const diffDay = Math.floor(diffHour / 24);
  return `${diffDay} 天前`;
}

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

function modelLines(record: Deployment): { primary: string; secondary: string; aliases: string[] } {
  const catalog = (record.model_name || '').trim();
  const aliases = (record.served_model_aliases?.length
    ? record.served_model_aliases
    : [record.served_model_name || '']
  ).map((name) => name.trim()).filter(Boolean);
  const served = aliases[0] || '';
  if (served && catalog && served !== catalog) {
    return { primary: served, secondary: catalog, aliases };
  }
  return { primary: served || catalog || '—', secondary: '', aliases };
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
  const [logDeployId, setLogDeployId] = useState<number | null>(null);
  const [logServiceName, setLogServiceName] = useState<string>('');
  const [filterServerId, setFilterServerId] = useState<number | undefined>(undefined);
  // 当前选中行（供智能体上下文回显/行高亮共用一份状态）
  const selectedDeploymentId = useAgentPanelStore(
    (state) => (state.pageContext.selected_ids?.deployment_id as number | undefined) ?? null,
  );
  const [filterModelName, setFilterModelName] = useState<string>('');
  const [searchText, setSearchText] = useState('');
  const [searchInput, setSearchInput] = useState('');
  const [filterStatus, setFilterStatus] = useState<string>('');
  const [sortBy, setSortBy] = useState<{ field: string | null; order: 'ascend' | 'descend' | null }>({ field: 'created_at', order: 'descend' });
  const [page, setPage] = useState(1);
  const [selectedRowKeys, setSelectedRowKeys] = useState<React.Key[]>([]);
  const [batchDeleting, setBatchDeleting] = useState(false);
  const [scanProgress, setScanProgress] = useState<ScanProgress[]>([]);
  const [scanPopoverOpen, setScanPopoverOpen] = useState(false);
  const [selectedServerIds, setSelectedServerIds] = useState<number[]>([]);
  const [scanMode, setScanMode] = useState<'quick' | 'scan'>('quick');
  const [lastScanTime, setLastScanTime] = useState<string>('');
  // 部署列表请求序号：轮询 vs 显式刷新（删除后 fetchData）并发时，
  // 丢弃过期响应，防止已删除的部署被慢的轮询响应「复活」到界面上
  const deployFetchSeq = useRef(0);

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
    fetchData();
    // 浏览器通知权限：默认不弹授权框（骚扰），首次点击页面时再请求
    if (typeof Notification !== 'undefined' && Notification.permission === 'default') {
      const requestOnce = () => {
        Notification.requestPermission();
        document.removeEventListener('click', requestOnce);
      };
      document.addEventListener('click', requestOnce);
      return () => document.removeEventListener('click', requestOnce);
    }
  }, []);

  // 搜索词防抖落定后的查询参数：空串 = 全量（与后端约定一致）
  // 走 ref 镜像避免 effect 依赖膨胀（轮询/SSE 回调里用的是首渲染闭包）
  const searchParamsRef = useRef<{ search?: string }>({});

  const fetchData = async () => {
    setLoading(true);
    // 显式刷新会越过轮询序号，用它推进序号即可压掉在途的轮询响应
    const seq = ++deployFetchSeq.current;
    try {
      const [serverRes, deployRes] = await Promise.all([
        getServers(),
        getDeployments(searchParamsRef.current),
      ]);
      if (seq !== deployFetchSeq.current) return; // 已被更新的请求覆盖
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
      deployments.flatMap((d) => {
        const lines = modelLines(d);
        return [lines.primary, lines.secondary, ...lines.aliases].filter((name) => name && name !== '—');
      }),
    ),
  );

  // 轮询专用：只拉部署列表、不置 loading（避免表格 15s 闪一次加载态）、不弹提示。
  // 服务器列表变化极少，轮询不必带。
  // 序号守卫：慢的轮询响应晚于用户操作（删除/克隆/刷新）落地时，
  // 直接丢弃，避免被删的部署「复活」显示到下个周期。
  const refreshDeploymentsQuietly = async () => {
    const seq = ++deployFetchSeq.current;
    try {
      const deployRes = await getDeployments(searchParamsRef.current);
      if (seq !== deployFetchSeq.current) return;
      setDeployments(deployRes.data);
    } catch {
      // 轮询失败静默忽略，下个周期重试
    }
  };

  // 搜索防抖：300ms 内连续键入只发一次请求（走后端 search 参数）
  useEffect(() => {
    const timer = setTimeout(() => {
      setSearchText(searchInput.trim());
      setPage(1);
    }, 300);
    return () => clearTimeout(timer);
  }, [searchInput]);

  // 搜索词落定后重拉列表（后端过滤）；更新 ref 供轮询/SSE 闭包读取最新参数
  useEffect(() => {
    searchParamsRef.current = searchText ? { search: searchText } : {};
    refreshDeploymentsQuietly();
     
  }, [searchText]);

  // 同服务器同端口冲突检测：running 记录与 stopped 残留并存时标警示
  const portConflictKeys = useMemo(() => {
    const seen = new Map<string, number>();
    for (const d of deployments) {
      if (!d.port) continue;
      const key = `${d.server_id}:${d.port}`;
      seen.set(key, (seen.get(key) ?? 0) + 1);
    }
    const conflicts = new Set<string>();
    for (const [key, count] of seen) {
      if (count > 1) conflicts.add(key);
    }
    return conflicts;
  }, [deployments]);

  const filteredDeployments = deployments.filter((d) => {
    if (filterServerId !== undefined && d.server_id !== filterServerId) return false;
    if (filterStatus && d.status !== filterStatus) return false;
    if (filterModelName) {
      const lines = modelLines(d);
      const dModel = [lines.primary, lines.secondary, ...lines.aliases].filter(Boolean).join(' ');
      if (!dModel.toLowerCase().includes(filterModelName.toLowerCase())) return false;
    }
    return true;
  });

  // 排序（客户端）：创建时间 / 状态 / 服务器名
  const sortedDeployments = useMemo(() => {
    if (!sortBy.field || !sortBy.order) return filteredDeployments;
    const dir = sortBy.order === 'ascend' ? 1 : -1;
    const sorted = [...filteredDeployments].sort((a, b) => {
      switch (sortBy.field) {
        case 'created_at': {
          const ta = new Date(a.created_at).getTime() || 0;
          const tb = new Date(b.created_at).getTime() || 0;
          return (ta - tb) * dir;
        }
        case 'status': {
          // 排序权重：running > pending > failed > stopped，直观聚合同状态行
          const weight: Record<string, number> = { running: 4, pending: 3, starting: 3, failed: 2, stopped: 1 };
          return ((weight[a.status] ?? 0) - (weight[b.status] ?? 0)) * dir;
        }
        case 'server_id': {
          // 列表显示 IP，排序也按 IP（字符串比较对 IPv4 内网地址已够用）
          const na = servers.find((s) => s.id === a.server_id)?.ip ?? '';
          const nb = servers.find((s) => s.id === b.server_id)?.ip ?? '';
          return na.localeCompare(nb, 'zh-CN') * dir;
        }
        default:
          return 0;
      }
    });
    return sorted;
  }, [filteredDeployments, sortBy, servers]);

  const PAGE_SIZE = 20;
  const pagedDeployments = useMemo(() => {
    const start = (page - 1) * PAGE_SIZE;
    return sortedDeployments.slice(start, start + PAGE_SIZE);
  }, [sortedDeployments, page]);
  // 过滤条件变化时回第 1 页，防止停留在空页
  useEffect(() => {
    setPage(1);
  }, [filterServerId, filterStatus, filterModelName, searchText]);

  const handleQuickRefresh = async () => {
    setLoading(true);
    // 与 fetchData 一致走序号协议：压掉在途的轮询响应，
    // 防止慢的轮询响应晚到覆盖刚刷新的数据
    const seq = ++deployFetchSeq.current;
    try {
      const [serverRes, deployRes] = await Promise.all([
        getServers(),
        getDeployments(searchParamsRef.current),
      ]);
      if (seq !== deployFetchSeq.current) return;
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

        // 扫描循环的列表更新也走序号协议：每台扫完拉一次最新列表，
        // 但不能绕过协议——否则与并发的轮询/SSE 刷新互相覆盖
        await refreshDeploymentsQuietly();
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
          setSelectedRowKeys((keys) => keys.filter((k) => k !== id));
          fetchData();
        } catch (e) {
          message.error('删除失败');
        }
      },
    });
  };

  // ====== 批量删除（治理 stopped 残留等）======
  const handleBatchDelete = () => {
    const targets = deployments.filter((d) => selectedRowKeys.includes(d.id));
    if (targets.length === 0) return;
    Modal.confirm({
      title: `确认批量删除 ${targets.length} 个部署？`,
      content: (
        <div>
          <div style={{ marginBottom: 8 }}>
            将逐条执行 docker rm -f 并移除平台记录（部署方式自动保存为方案）：
          </div>
          <ul style={{ maxHeight: 180, overflow: 'auto', paddingLeft: 18, margin: 0 }}>
            {targets.map((d) => (
              <li key={d.id}>
                <code>{d.service_name}</code>
                <span style={{ color: 'var(--text-secondary)', marginLeft: 6 }}>
                  （{statusDisplayText(d.status)}）
                </span>
              </li>
            ))}
          </ul>
        </div>
      ),
      okText: `删除 ${targets.length} 项`,
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        setBatchDeleting(true);
        try {
          const res = await batchDeleteDeployments(targets.map((d) => d.id));
          const { deleted, results } = res.data;
          const failed = results.filter((r) => !r.ok);
          if (failed.length === 0) {
            message.success(`批量删除完成：${deleted} 项`);
          } else {
            message.warning(`删除 ${deleted} 项，失败 ${failed.length} 项：${failed.map((f) => `#${f.id}`).join('、')}`);
          }
          setSelectedRowKeys([]);
          fetchData();
        } catch (e) {
          message.error('批量删除请求失败');
        } finally {
          setBatchDeleting(false);
        }
      },
    });
  };

  // ====== 生命周期操作（停止/启动/重启）=====
  const [lifecycleBusy, setLifecycleBusy] = useState<Record<number, string>>({});

  const handleLifecycle = (record: Deployment, action: 'stop' | 'start' | 'restart') => {
    const verb = { stop: '停止', start: '启动', restart: '重启' }[action];
    // stop 会让服务中断、restart 会断在线请求，二次确认
    if (action !== 'start') {
      Modal.confirm({
        title: `确认${verb}服务？`,
        content: `${record.service_name} 将执行 docker ${action}。${action === 'stop' ? '记录保留，可随时再启动。' : '正在处理的请求会被中断。'}`,
        okText: verb,
        okButtonProps: action === 'stop' ? { danger: true } : undefined,
        cancelText: '取消',
        onOk: async () => {
          setLifecycleBusy((prev) => ({ ...prev, [record.id]: action }));
          try {
            await controlDeploymentLifecycle(record.id, action);
            message.info(`${verb}指令已提交，状态稍后自动更新`);
            refreshDeploymentsQuietly();
          } catch (e: any) {
            message.error(`${verb}失败: ${e?.response?.data?.detail || '未知错误'}`);
          } finally {
            setLifecycleBusy((prev) => {
              const next = { ...prev };
              delete next[record.id];
              return next;
            });
          }
        },
      });
      return;
    }
    // start 无破坏性，直接执行
    setLifecycleBusy((prev) => ({ ...prev, [record.id]: action }));
    controlDeploymentLifecycle(record.id, action)
      .then(() => {
        message.info('启动指令已提交，状态稍后自动更新');
        refreshDeploymentsQuietly();
      })
      .catch((e: any) => message.error(`启动失败: ${e?.response?.data?.detail || '未知错误'}`))
      .finally(() => {
        setLifecycleBusy((prev) => {
          const next = { ...prev };
          delete next[record.id];
          return next;
        });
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

  // SSE 事件回调经 ref 中转拿到的是首渲染闭包（读不到最新 state），
  // 用 ref 镜像「是否有弹窗打开/深扫中」，供事件处理器做与轮询一致的跳过判断
  const uiBusyRef = useRef(false);
  useEffect(() => {
    uiBusyRef.current =
      loading ||
      scanProgress.some((p) => p.status === 'scanning') ||
      yamlModalOpen || logModalOpen || curlModalOpen || cloneOpen || connCardOpen;
  }, [loading, scanProgress, yamlModalOpen, logModalOpen, curlModalOpen, cloneOpen, connCardOpen]);

  // 实时事件流：后端状态变化（watch/扫描/生命周期/部署终态）推送过来即拉一次列表。
  // 与 15s 轮询互补——事件流负责「秒级即时」，轮询负责兜底（SSE 断开期间不丢更新）。
  useDeployEvents(
    (e) => {
      if (e.type === 'deployment.status' || e.type === 'deployment.deleted' || e.type === 'deployment.discovered') {
        // 失败/删除事件发浏览器通知（页面在后台时用户能第一时间感知）
        const st = e.type === 'deployment.deleted' ? 'deleted' : (e.data as { status?: string })?.status;
        if (st === 'failed' || st === 'deleted') {
          const name = (e.data as { service_name?: string })?.service_name || `部署 #${e.deploy_id ?? ''}`;
          const title = st === 'deleted' ? '部署已移除' : '部署失败';
          if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
            new Notification(`流光 · ${title}`, { body: String(name), tag: `deploy-${e.deploy_id}` });
          }
        }
        // 打开弹窗/深扫中不打扰（与轮询守卫同策略）
        if (document.hidden || uiBusyRef.current) return;
        refreshDeploymentsQuietly();
      }
    },
    // SSE 重连成功：断线期间事件丢失，全量兜底
    () => refreshDeploymentsQuietly(),
  );

  // 轮询更新：部署列表的真实状态由后端扫描/watch 异步写库，页面不刷新
  // 就永远看不到。15s 轻量拉一次列表（本地 SQLite 查询，无 SSH 开销）。
  // 深扫进行中/弹窗打开时跳过，避免覆盖用户正在看的数据。
  // （放在各弹窗状态声明之后——effect 里要引用 cloneOpen 等。）
  useEffect(() => {
    const POLL_INTERVAL_MS = 15000;
    // 统一守卫：定时器与 visibilitychange 共用，防止深扫/弹窗打开时切回标签页
    // 触发的即时刷新覆盖扫描循环刚写入的数据
    const shouldSkipPoll = () => {
      if (document.visibilityState !== 'visible') return true;
      if (loading || scanProgress.some((p) => p.status === 'scanning')) return true;
      if (yamlModalOpen || logModalOpen || curlModalOpen || cloneOpen || connCardOpen) return true;
      return false;
    };
    const timer = window.setInterval(() => {
      if (shouldSkipPoll()) return;
      refreshDeploymentsQuietly();
    }, POLL_INTERVAL_MS);
    // 切回页面标签页时立即拉一次（用户回来第一时间看到最新状态）
    const onFocus = () => {
      if (shouldSkipPoll()) return;
      refreshDeploymentsQuietly();
    };
    document.addEventListener('visibilitychange', onFocus);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onFocus);
    };
     
  }, [loading, scanProgress, yamlModalOpen, logModalOpen, curlModalOpen, cloneOpen, connCardOpen]);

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
  // 卸载时清掉防抖定时器：否则切页后 300ms 到点仍会触发
  // handlePreviewClone，其 setCloneLoading(true) 在 await 之前无卸载检查
  useEffect(() => {
    return () => {
      if (cloneDebounceRef.current) clearTimeout(cloneDebounceRef.current);
    };
  }, []);
  const handleCloneFormChange = () => {
    // 表单变化即意味着预览即将过期：立即清掉旧预览 + 禁用提交，
    // 防止用户拿着 A 服务器的预览参数提交到 B 服务器
    setClonePreview(null);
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

  const handleViewLogs = (record: Deployment) => {
    setLogDeployId(record.id);
    setLogServiceName(record.service_name);
    setLogModalOpen(true);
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
      sorter: true,
      sortOrder: sortBy.field === 'server_id' ? sortBy.order : null,
      render: (id: number) => {
        const server = servers.find((s) => s.id === id);
        return server ? (
          <span className="flex items-center gap-1.5">
            <ServerIcon size={14} className="text-text-muted" />
            {server.ip}
          </span>
        ) : id;
      },
    },
    {
      title: '模型名',
      dataIndex: 'model_name',
      key: 'model_name',
      render: (_text: string, record: Deployment) => {
        const lines = modelLines(record);
        const aliasTip = lines.aliases.length > 1
          ? `接口模型名：${lines.aliases.join('、')}`
          : (lines.secondary ? '上行是调用时要填的模型名，下行是权重目录名' : '');
        const body = (
          <span className="flex flex-col min-w-0">
            <span style={{ color: 'var(--text-secondary)' }}>{lines.primary}</span>
            {lines.secondary && (
              <span className="text-xs truncate" style={{ color: 'var(--text-muted, var(--text-secondary))' }}>
                {lines.secondary}
              </span>
            )}
          </span>
        );
        return aliasTip ? <Tooltip title={aliasTip}>{body}</Tooltip> : body;
      },
    },
    {
      title: '地址',
      key: 'address',
      render: (_: unknown, record: Deployment) => {
        // port=0：训练任务等非 HTTP 服务，无访问地址语义
        if (!record.port) {
          return (
            <Tooltip title="未映射服务端口（训练任务等非服务型部署）">
              <Tag>非服务</Tag>
            </Tooltip>
          );
        }
        const server = servers.find((s) => s.id === record.server_id);
        const ip = server?.ip || `服务器#${record.server_id}`;
        const addr = `${ip}:${record.port}`;
        const conflicted = portConflictKeys.has(`${record.server_id}:${record.port}`);
        const body = (
          <span
            className="inline-flex items-center gap-1 cursor-pointer"
            style={{ color: '#8AB4FF' }}
            onClick={async () => {
              if (await copyToClipboard(`http://${addr}`)) message.success(`已复制 http://${addr}`);
              else message.error('复制失败，请手动选择复制');
            }}
          >
            <Globe size={13} className="shrink-0" />
            {addr}
          </span>
        );
        return conflicted ? (
          <Tooltip title="该服务器上存在多条同端口记录（可能有 stopped 残留），实际生效以运行中容器为准">
            <span className="inline-flex items-center gap-1">
              {body}
              <AlertTriangle size={13} style={{ color: '#D97706' }} />
            </span>
          </Tooltip>
        ) : body;
      },
    },
    {
      title: (
        <Tooltip title="容器是否启动（docker 容器运行/停止状态）">
          <span>运行状态</span>
        </Tooltip>
      ),
      dataIndex: 'status',
      key: 'status',
      sorter: true,
      sortOrder: sortBy.field === 'status' ? sortBy.order : null,
      render: (status: string) => {
        const colors = statusColorMap[status] || { bg: 'rgba(107,114,128,0.1)', text: '#6B7280' };
        return (
          <span
            className="inline-flex items-center px-2.5 py-1 rounded-lg text-xs font-medium"
            style={{ background: colors.bg, color: colors.text }}
          >
            {statusDisplayText(status)}
          </span>
        );
      },
    },
    {
      title: (
        <Tooltip title="模型服务是否可用（对服务端点的健康探测结论）">
          <span>健康状态</span>
        </Tooltip>
      ),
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
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      sorter: true,
      defaultSortOrder: 'descend' as const,
      sortOrder: sortBy.field === 'created_at' ? sortBy.order : null,
      render: (createdAt: string) => (
        <Tooltip title={new Date(createdAt).toLocaleString('zh-CN')}>
          <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
            {relativeTime(createdAt)}
          </span>
        </Tooltip>
      ),
    },
    {
      title: '操作',
      key: 'action',
      width: 230,
      render: (_: any, record: Deployment) => {
        const moreItems = [
          {
            key: 'yaml',
            icon: <FileText size={14} />,
            label: '配置（YAML）',
            onClick: () => handleViewYaml(record.id),
          },
          {
            key: 'health',
            icon: checkingHealth[record.id]
              ? <Loader2 size={14} className="animate-spin" />
              : <Activity size={14} />,
            label: '健康检查',
            disabled: checkingHealth[record.id],
            onClick: () => handleHealthCheck(record.id),
          },
          {
            key: 'clone',
            icon: <Copy size={14} />,
            label: '克隆部署',
            onClick: () => handleOpenClone(record),
          },
          {
            key: 'lifecycle',
            icon: record.status === 'stopped' ? <Play size={14} /> : <Square size={14} />,
            label: record.status === 'stopped' ? '启动服务' : '停止服务',
            danger: record.status !== 'stopped',
            disabled: !!lifecycleBusy[record.id] || record.status === 'pending' || record.status === 'failed',
            onClick: () => handleLifecycle(record, record.status === 'stopped' ? 'start' : 'stop'),
          },
          {
            key: 'restart',
            icon: <RotateCw size={14} />,
            label: '重启服务',
            disabled: !!lifecycleBusy[record.id] || record.status === 'stopped' || record.status === 'pending' || record.status === 'starting' || record.status === 'failed',
            onClick: () => handleLifecycle(record, 'restart'),
          },
          { type: 'divider' as const },
          {
            key: 'delete',
            icon: <Trash2 size={14} />,
            label: '删除',
            danger: true,
            onClick: () => handleDelete(record.id),
          },
        ];
        return (
          <Space size={4}>
            <Tooltip title="详情">
              <Button type="text" size="small" icon={<Eye size={14} />} onClick={() => handleShowDetail(record)} />
            </Tooltip>
            <Tooltip title="日志">
              <Button type="text" size="small" icon={<Terminal size={14} />} onClick={() => handleViewLogs(record)} />
            </Tooltip>
            <Tooltip title="CURL">
              <Button type="text" size="small" icon={<Code size={14} />} onClick={() => handleShowCurl(record.id)} />
            </Tooltip>
            <Tooltip title="连接信息">
              <Button type="text" size="small" icon={<Link2 size={14} />} onClick={() => handleShowConnCard(record.id)} />
            </Tooltip>
            <Dropdown
              menu={{ items: moreItems }}
              trigger={['click']}
              placement="bottomRight"
            >
              <Button
                type="text"
                size="small"
                icon={
                  lifecycleBusy[record.id]
                    ? <Loader2 size={14} className="animate-spin" />
                    : <MoreHorizontal size={14} />
                }
              />
            </Dropdown>
          </Space>
        );
      },
    },
  ];

  const detailRecord = selectedDeploy
    ? (deployments.find((item) => item.id === selectedDeploy.id) ?? selectedDeploy)
    : null;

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
          {selectedRowKeys.length > 0 && (
            <Button
              size="small"
              danger
              icon={<Trash2 size={13} />}
              loading={batchDeleting}
              onClick={handleBatchDelete}
            >
              删除所选 ({selectedRowKeys.length})
            </Button>
          )}
          {lastScanTime && (
            <span className="flex items-center gap-1 text-xs" style={{ color: 'var(--text-secondary)' }}>
              <Clock size={12} />
              最后更新 {lastScanTime}
            </span>
          )}
        </div>
        <div className="flex items-center gap-3">
          <Input
            allowClear
            placeholder="搜索服务名 / 模型名"
            prefix={<Activity size={13} style={{ color: 'var(--text-muted)' }} />}
            style={{ width: 190 }}
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
          />
          <select
            className="px-3 py-1.5 rounded-lg text-sm border"
            style={{
              background: 'var(--bg-card)',
              borderColor: 'var(--border)',
              color: 'var(--text-secondary)',
              minWidth: 120,
            }}
            value={filterStatus}
            onChange={(e) => setFilterStatus(e.target.value)}
          >
            <option value="">全部状态</option>
            <option value="running">运行中</option>
            <option value="stopped">已停止</option>
            <option value="failed">失败</option>
            <option value="pending">部署中</option>
            <option value="starting">启动中</option>
          </select>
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
          dataSource={pagedDeployments}
          rowKey="id"
          loading={loading}
          pagination={{
            current: page,
            pageSize: PAGE_SIZE,
            total: sortedDeployments.length,
            showSizeChanger: false,
            showTotal: (total) => `共 ${total} 条`,
            onChange: (p) => setPage(p),
            style: { marginRight: 16 },
          }}
          rowSelection={{
            selectedRowKeys,
            onChange: setSelectedRowKeys,
          }}
          className="!border-0"
          onChange={(_pagination, _filters, sorter: any) => {
            // antd 多列 sorter 会传数组；本表每次只允许一列排序
            const s = Array.isArray(sorter) ? sorter[0] : sorter;
            if (!s || !s.order) {
              setSortBy({ field: null, order: null });
            } else {
              setSortBy({ field: s.field as string, order: s.order as 'ascend' | 'descend' });
            }
          }}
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
            disabled={!clonePreview || cloneLoading}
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

      {/* Log Modal（增强版：过滤/只看错误/导出/自动重连） */}
      <DeploymentLogModal
        open={logModalOpen}
        onClose={() => setLogModalOpen(false)}
        deployId={logDeployId}
        serviceName={logServiceName}
      />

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
            <span>{detailRecord?.service_name}</span>
          </div>
        }
        placement="right"
        width={600}
        onClose={() => setDetailDrawerOpen(false)}
        open={detailDrawerOpen}
      >
        {detailRecord && (
          <div className="space-y-6">
            {/* Status Section */}
            <div className="flex items-center gap-4">
              <Badge
                status={detailRecord.status === 'running' ? 'success' : detailRecord.status === 'failed' ? 'error' : 'processing'}
                text={detailRecord.status}
              />
              {detailRecord.health_status && (
                <Badge
                  status={badgeStatusForHealth(detailRecord.health_status, detailRecord.health_reachability)}
                  text={`健康: ${healthStatusDisplayText(detailRecord.health_status, detailRecord.health_reachability)}`}
                />
              )}
            </div>

            {/* Basic Info */}
            <Descriptions title="基本信息" column={2} size="small" bordered>
              <Descriptions.Item label="服务名">{detailRecord.service_name}</Descriptions.Item>
              <Descriptions.Item label="服务器">
                {servers.find(s => s.id === detailRecord.server_id)?.name || detailRecord.server_id}
              </Descriptions.Item>
              <Descriptions.Item label="模型">
                {modelLines(detailRecord).primary}
                {modelLines(detailRecord).secondary ? `（${modelLines(detailRecord).secondary}）` : ''}
              </Descriptions.Item>
              <Descriptions.Item label="镜像">{detailRecord.image}</Descriptions.Item>
              <Descriptions.Item label="GPU">{detailRecord.gpus}</Descriptions.Item>
              <Descriptions.Item label="端口">{detailRecord.port || '—'}</Descriptions.Item>
              <Descriptions.Item label="类型">
                <Tag>{detailRecord.service_type || 'chat'}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="协议">{detailRecord.protocol || 'http'}</Descriptions.Item>
            </Descriptions>

            {/* Template Info */}
            {detailRecord.template_name && (
              <Descriptions title="模板信息" column={1} size="small" bordered>
                <Descriptions.Item label="模板名称">{detailRecord.template_name}</Descriptions.Item>
              </Descriptions>
            )}

            {/* Health Check */}
            {detailRecord.health_url && (
              <Descriptions title="健康检查" column={1} size="small" bordered>
                <Descriptions.Item label="检测端点">
                  <code className="text-xs">{detailRecord.health_url}</code>
                </Descriptions.Item>
                <Descriptions.Item label="状态">
                  <Badge
                    status={badgeStatusForHealth(detailRecord.health_status, detailRecord.health_reachability)}
                    text={healthStatusDisplayText(detailRecord.health_status, detailRecord.health_reachability)}
                  />
                </Descriptions.Item>
              </Descriptions>
            )}

            {/* Consul Info */}
            {detailRecord.consul_token_source && (
              <Descriptions title="Consul" column={1} size="small" bordered>
                <Descriptions.Item label="Token 来源">{detailRecord.consul_token_source}</Descriptions.Item>
              </Descriptions>
            )}

            {/* Created */}
            <div className="text-xs" style={{ color: 'var(--text-secondary)' }}>
              创建时间: {new Date(detailRecord.created_at).toLocaleString('zh-CN')}
            </div>
          </div>
        )}
      </Drawer>
    </motion.div>
  );
};

export default DeployListPage;
