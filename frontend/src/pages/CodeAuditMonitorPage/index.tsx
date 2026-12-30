import { useCallback, useEffect, useMemo, useState } from 'react';
import { motion } from 'framer-motion';
import {
  Badge,
  Button,
  Spin,
  Table,
  Tag,
  Typography,
  message,
} from 'antd';
import type { ColumnsType, TablePaginationConfig } from 'antd/es/table';
import type { FilterValue, SorterResult } from 'antd/es/table/interface';
import { ExternalLink, RefreshCw, ShieldCheck } from 'lucide-react';
import { getCodeAuditMonitor } from '../../api';
import type { CodeAuditMonitorResponse, CodeAuditServiceStatus } from '../../types';

const POLL_INTERVAL_MS = 10000;
const DEFAULT_PAGE_SIZE = 10;

type TableFilters = {
  model_name?: FilterValue | null;
  host?: FilterValue | null;
  running?: FilterValue | null;
  waiting?: FilterValue | null;
  request_total?: FilterValue | null;
};

function formatUpdatedAt(iso: string | null): string {
  if (!iso) return '-';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString();
}


export default function CodeAuditMonitorPage() {
  const [data, setData] = useState<CodeAuditMonitorResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [tableFilters, setTableFilters] = useState<TableFilters>({});
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);

  const fetchData = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const res = await getCodeAuditMonitor();
      setData(res.data);
    } catch {
      // 定时轮询失败静默（后端不可达时每 10s 一个 toast 会刷屏）；
      // 手动刷新才提示
      if (!silent) message.error('获取监控数据失败');
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchData();
    const interval = setInterval(() => fetchData(true), POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [fetchData]);

  const services = data?.services ?? [];

  const modelFilters = useMemo(
    () =>
      Array.from(new Set(services.map((item) => item.model_name).filter(Boolean)))
        .sort((a, b) => a.localeCompare(b, 'zh-CN'))
        .map((model) => ({ text: model, value: model })),
    [services],
  );

  const hostFilters = useMemo(
    () =>
      Array.from(new Set(services.map((item) => item.host).filter(Boolean)))
        .sort((a, b) => a.localeCompare(b, 'zh-CN'))
        .map((host) => ({ text: host, value: host })),
    [services],
  );

  const loadFilters = [
    { text: '> 0', value: 'gt0' },
    { text: '= 0', value: 'eq0' },
  ];

  const columns: ColumnsType<CodeAuditServiceStatus> = [
    {
      title: '模型名称',
      dataIndex: 'model_name',
      key: 'model_name',
      filters: modelFilters,
      filteredValue: tableFilters.model_name ?? null,
      filterSearch: true,
      filterMultiple: true,
      onFilter: (value, record) => record.model_name === value,
      sorter: (a, b) => (a.model_name || '').localeCompare(b.model_name || '', 'zh-CN'),
      defaultSortOrder: undefined,
      render: (text: string, record) => (
        <div>
          <div className="text-base font-semibold text-text-primary">{text || '-'}</div>
          {record.name && record.name !== text && (
            <div className="text-xs text-text-secondary mt-0.5">{record.name}</div>
          )}
        </div>
      ),
    },
    {
      title: 'Running',
      dataIndex: 'running',
      key: 'running',
      width: 120,
      align: 'center',
      filters: loadFilters,
      filteredValue: tableFilters.running ?? null,
      filterMultiple: true,
      onFilter: (value, record) => {
        const current = record.running ?? 0;
        if (value === 'gt0') return current > 0;
        if (value === 'eq0') return current === 0;
        return true;
      },
      sorter: (a, b) => (a.running ?? -1) - (b.running ?? -1),
      defaultSortOrder: 'descend',
      render: (value: number | null) => (
        <span className={`font-mono text-base ${(value ?? 0) > 0 ? 'text-emerald-600 font-semibold' : ''}`}>
          {value ?? '-'}
        </span>
      ),
    },
    {
      title: 'Waiting',
      dataIndex: 'waiting',
      key: 'waiting',
      width: 120,
      align: 'center',
      filters: loadFilters,
      filteredValue: tableFilters.waiting ?? null,
      filterMultiple: true,
      onFilter: (value, record) => {
        const current = record.waiting ?? 0;
        if (value === 'gt0') return current > 0;
        if (value === 'eq0') return current === 0;
        return true;
      },
      sorter: (a, b) => (a.waiting ?? -1) - (b.waiting ?? -1),
      render: (value: number | null) => (
        <span className={`font-mono text-base ${(value ?? 0) > 0 ? 'text-amber-600 font-semibold' : ''}`}>
          {value ?? '-'}
        </span>
      ),
    },
    {
      title: '处理总数',
      dataIndex: 'request_total',
      key: 'request_total',
      width: 140,
      align: 'center',
      sorter: (a, b) => (a.request_total ?? -1) - (b.request_total ?? -1),
      render: (value: number | null) => (
        <span className="font-mono text-base">{value?.toLocaleString() ?? '-'}</span>
      ),
    },
    {
      title: 'Grafana',
      dataIndex: 'grafana_url',
      key: 'grafana_url',
      width: 140,
      render: (url: string) => (
        <Button
          type="link"
          icon={<ExternalLink size={14} />}
          href={url}
          target="_blank"
          rel="noopener noreferrer"
          className="px-0"
        >
          打开仪表盘
        </Button>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 100,
      render: (status: CodeAuditServiceStatus['status']) => {
        const cfg = {
          ok: { color: 'success', text: '正常' },
          no_metrics: { color: 'warning', text: '指标不可用' },
          unreachable: { color: 'error', text: '不可达' },
        }[status] ?? { color: 'default', text: status };
        return <Tag color={cfg.color}>{cfg.text}</Tag>;
      },
    },
    {
      title: '地址',
      dataIndex: 'host',
      key: 'host',
      width: 220,
      filters: hostFilters,
      filteredValue: tableFilters.host ?? null,
      filterSearch: true,
      filterMultiple: true,
      onFilter: (value, record) => record.host === value,
      sorter: (a, b) =>
        (a.host || '').localeCompare(b.host || '', 'zh-CN') || (a.port ?? 0) - (b.port ?? 0),
      render: (_, record) => (
        <span className="font-mono text-sm">{record.url || `${record.host}:${record.port}`}</span>
      ),
    },
  ];

  const handleTableChange = (
    pagination: TablePaginationConfig,
    filters: Record<string, FilterValue | null>,
    _sorter: SorterResult<CodeAuditServiceStatus> | SorterResult<CodeAuditServiceStatus>[],
  ) => {
    if (pagination.pageSize && pagination.pageSize !== pageSize) {
      // 页大小变化后总页数变少时，保持当前页会停在空页，回到第一页
      setPageSize(pagination.pageSize);
      setPage(1);
    } else if (pagination.current) {
      setPage(pagination.current);
    }

    // 筛选变化后数据可能只剩一两页，回到第一页避免停留在空页
    const filtersChanged = (Object.keys(filters) as (keyof TableFilters)[]).some((key) => {
      const next = filters[key] ?? null;
      const prev = tableFilters[key] ?? null;
      return JSON.stringify(prev) !== JSON.stringify(next);
    });
    if (filtersChanged) setPage(1);

    setTableFilters({
      model_name: filters.model_name ?? null,
      host: filters.host ?? null,
      running: filters.running ?? null,
      waiting: filters.waiting ?? null,
      request_total: filters.request_total ?? null,
    });
  };

  const hasActiveFilters = Object.values(tableFilters).some(
    (value) => Array.isArray(value) && value.length > 0,
  );

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      className="p-8"
    >
      <div className="flex items-start justify-between mb-6">
        <div>
          <div className="flex items-center gap-3 mb-2">
            <div
              className="w-10 h-10 rounded-xl flex items-center justify-center"
              style={{ background: 'rgba(91,140,255,0.10)' }}
            >
              <ShieldCheck size={20} style={{ color: '#5B8CFF' }} />
            </div>
            <h1 className="text-2xl font-semibold text-text-primary m-0">
              代码审计 · 模型服务监控
            </h1>
          </div>
          <Typography.Text type="secondary">
            点击表头可筛选、排序；Running 默认按降序排列
          </Typography.Text>
        </div>

        <div className="flex items-center gap-4">
          <div className="text-sm text-text-secondary">
            上次更新：{formatUpdatedAt(data?.updated_at ?? null)}
          </div>
          <Badge status="processing" text="10s 自动刷新" />
          {hasActiveFilters && (
            <Button type="link" onClick={() => setTableFilters({})}>
              清除筛选
            </Button>
          )}
          <Button
            icon={<RefreshCw size={16} />}
            onClick={() => fetchData()}
            loading={loading}
          >
            刷新
          </Button>
        </div>
      </div>

      <Spin spinning={loading && !data}>
        <Table
          rowKey={(record) => record.url || `${record.host}:${record.port}`}
          columns={columns}
          dataSource={services}
          onChange={handleTableChange}
          pagination={{
            current: page,
            pageSize,
            showSizeChanger: true,
            pageSizeOptions: ['10', '20', '50', '100'],
            showTotal: (total) => `共 ${total} 个服务`,
          }}
          scroll={{ x: 960, y: 'calc(100vh - 260px)' }}
          sticky
          locale={{ emptyText: '暂无可用监控服务：配置的服务均不可达，请检查 backend/config/code_audit_monitor.json 中的地址或对应 vLLM 服务是否正常' }}
        />
      </Spin>
    </motion.div>
  );
}
