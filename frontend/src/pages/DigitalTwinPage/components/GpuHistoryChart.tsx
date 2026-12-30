import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Select, Spin, Tooltip } from 'antd';
import { LineChart, RefreshCw } from 'lucide-react';
import ReactECharts from 'echarts-for-react';
import { getServerGpuHistory, type GpuHistoryPoint } from '../../../api';

/**
 * GPU 指标历史趋势（数字孪生扩展）。
 *
 * 数据来自后端周期采样（默认 60s/次，保留 14 天），
 * 窗口 1h/6h/24h/7d，超长窗口自动按小时聚合（后端降采样）。
 * 曲线：利用率 %（左轴）+ 显存占用 %（左轴）+ 温度 ℃（右轴）。
 */
interface Props {
  serverId: number;
  serverName: string;
  /** 可选：初始选中的卡 */
  defaultGpu?: number;
}

const HOUR_OPTIONS = [
  { label: '1 小时', value: 1 },
  { label: '6 小时', value: 6 },
  { label: '24 小时', value: 24 },
  { label: '7 天', value: 168 },
];

const fmtTime = (iso: string) => {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};

const GpuHistoryChart: React.FC<Props> = ({ serverId, serverName, defaultGpu }) => {
  const [hours, setHours] = useState(24);
  const [gpu, setGpu] = useState<number | undefined>(defaultGpu);
  const [points, setPoints] = useState<GpuHistoryPoint[]>([]);
  const [gpus, setGpus] = useState<number[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fetchSeq = useRef(0);

  useEffect(() => {
    const seq = ++fetchSeq.current;
    setLoading(true);
    setError(null);
    getServerGpuHistory(serverId, hours, gpu)
      .then((res) => {
        if (seq !== fetchSeq.current) return;
        setPoints(res.data.points || []);
        setGpus(res.data.gpus || []);
      })
      .catch((e) => {
        if (seq !== fetchSeq.current) return;
        setError(e?.response?.data?.detail || '历史数据加载失败（采样器可能刚启动，稍后再试）');
        setPoints([]);
      })
      .finally(() => {
        if (seq === fetchSeq.current) setLoading(false);
      });
  }, [serverId, hours, gpu]);

  const option = useMemo(() => {
    const times = Array.from(new Set(points.map((p) => p.t))).sort();
    const timeLabels = times.map(fmtTime);

    // 按卡过滤后再按时间建 Map：全部卡的数据点在同一时刻各有一条，
    // 若不先过滤，其他卡的点会把本卡的值覆盖成 null（叠加视图曲线损毁）
    const mkSeries = (g: number, get: (p: GpuHistoryPoint) => number | null) => {
      const byTime = new Map<string, number | null>();
      points.filter((p) => p.gpu === g).forEach((p) => byTime.set(p.t, get(p)));
      return times.map((t) => byTime.get(t) ?? null);
    };

    // 全部卡叠加展示（分卡分色）或选中单卡
    const gpuList = gpu !== undefined ? [gpu] : gpus;
    const palette = ['#5B8CFF', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6', '#EC4899', '#14B8A6', '#F97316'];

    const utilSeries = gpuList.map((g, i) => ({
      name: `GPU${g} 利用率`,
      type: 'line' as const,
      yAxisIndex: 0,
      showSymbol: false,
      lineStyle: { width: 1.5 },
      itemStyle: { color: palette[i % palette.length] },
      data: mkSeries(g, (p) => p.util).map((v, k) => [k, v]),
    }));
    const memSeries = gpuList.map((g, i) => ({
      name: `GPU${g} 显存`,
      type: 'line' as const,
      yAxisIndex: 0,
      showSymbol: false,
      lineStyle: { width: 1, type: 'dashed' as const },
      itemStyle: { color: palette[i % palette.length], opacity: 0.65 },
      data: mkSeries(g, (p) => (p.mem_total ? Math.round((p.mem_used / p.mem_total) * 100) : null)).map((v, k) => [k, v]),
    }));
    const tempSeries = gpu !== undefined
      ? [{
          name: `GPU${gpu} 温度`,
          type: 'line' as const,
          yAxisIndex: 1,
          showSymbol: false,
          lineStyle: { width: 1, opacity: 0.5 },
          itemStyle: { color: '#9CA3AF' },
          data: mkSeries(gpu, (p) => p.temp).map((v, k) => [k, v]),
        }]
      : [];

    return {
      animation: false,
      grid: { left: 44, right: 40, top: 32, bottom: 24 },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'line' },
        formatter: (params: unknown) => {
          const arr = params as { dataIndex: number; seriesName: string; value: [number, number | null] }[];
          if (!arr?.length) return '';
          const t = timeLabels[arr[0].dataIndex] ?? '';
          const rows = arr
            .filter((p) => p.value?.[1] != null)
            .map((p) => `${p.seriesName}: <b>${p.value[1]}</b>`);
          return [t, ...rows].join('<br/>');
        },
      },
      legend: { top: 0, type: 'scroll', textStyle: { fontSize: 11 } },
      xAxis: {
        type: 'category',
        data: timeLabels,
        axisLabel: { fontSize: 10, interval: Math.ceil(timeLabels.length / 8) },
      },
      yAxis: [
        { type: 'value', max: 100, axisLabel: { formatter: '{value}%' }, splitLine: { lineStyle: { opacity: 0.15 } } },
        { type: 'value', name: '℃', splitLine: { show: false }, axisLabel: { fontSize: 10 } },
      ],
      series: [...utilSeries, ...memSeries, ...tempSeries],
    };
  }, [points, gpus, gpu]);

  return (
    <div
      className="rounded-2xl p-4"
      style={{ background: 'var(--bg-card)', border: '1px solid var(--border)' }}
    >
      <div className="flex items-center gap-2 mb-3 flex-wrap">
        <LineChart size={15} className="text-primary" />
        <span className="text-sm font-medium" style={{ color: 'var(--text)' }}>
          GPU 历史趋势 · {serverName}
        </span>
        <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
          实线=利用率 虚线=显存占比
        </span>
        <div className="flex-1" />
        <Select
          size="small"
          style={{ width: 110 }}
          value={gpu}
          onChange={setGpu}
          allowClear
          placeholder="全部 GPU"
          options={gpus.map((g) => ({ value: g, label: `GPU ${g}` }))}
        />
        <Select
          size="small"
          style={{ width: 96 }}
          value={hours}
          onChange={setHours}
          options={HOUR_OPTIONS}
        />
        <Tooltip title="刷新">
          <RefreshCw
            size={14}
            className="cursor-pointer text-text-muted hover:text-primary"
            onClick={() => {
              const seq = ++fetchSeq.current;
              setLoading(true);
              getServerGpuHistory(serverId, hours, gpu)
                .then((res) => {
                  if (seq !== fetchSeq.current) return;
                  setPoints(res.data.points || []);
                  setGpus(res.data.gpus || []);
                  setError(null);
                })
                .catch((e) => {
                  if (seq !== fetchSeq.current) return;
                  setError(e?.response?.data?.detail || '历史数据加载失败');
                })
                .finally(() => {
                  if (seq === fetchSeq.current) setLoading(false);
                });
            }}
          />
        </Tooltip>
      </div>

      <Spin spinning={loading}>
        {error ? (
          <div className="py-10 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
            {error}
          </div>
        ) : points.length === 0 && !loading ? (
          <div className="py-10 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
            暂无采样数据（采样器每 60s 采集一次，稍后再看）
          </div>
        ) : (
          <ReactECharts
            option={option}
            notMerge
            lazyUpdate
            style={{ height: 260 }}
            opts={{ renderer: 'canvas' }}
          />
        )}
      </Spin>
    </div>
  );
};

export default GpuHistoryChart;
